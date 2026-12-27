-- 068: 0.7.1 / #260 M1 · 自定义字段（custom fields）三层数据模型
-- Custom fields: definition layer (field_defs) + value layer (field_values)
--               + append-only event layer (field_events)
--
-- 对应设计：docs/design/custom-fields.md（自定义字段 · v2）
--           §2.1 field_defs / §2.2 field_values / §2.3 field_events
--           §2.4 迁移 068 与 schema_flags.custom_fields_v1 / §2.5 legacy 映射
-- 对应代码：src/shepherd/flow/db.py（RUNTIME_REQUIRED_TABLES / _missing_runtime_schema
--           与迁移逐字同构；_ensure_custom_fields 做一次性 legacy 复制 + schema_flags 标记）
--           src/shepherd/flow/custom_fields.py（validate_and_encode / decode /
--           canonical_filter_value：11 种值类型的唯一校验编码入口，M1 落地）
--           src/shepherd/flow/commands.py（delete_project 的项目级清理清单）
--           src/shepherd/cron/scheduler.py（NEW_STATE_TABLES 备份核对表清单）
--
-- requires-table: projects, project_field_defs
--
-- 为什么需要：
--   * 0.7.0 之前只有 legacy ``project_field_defs``（定义行，无取值、无事件、无类型化索引），
--     ``issue.custom_fields.<key>`` 投影恒缺失。v2 按「定义 / 值 / 事件」三层把自定义字段
--     落进 flow.db：本迁移只建表 + 索引 + 触发器 + 一次性复制 legacy 定义行。
--   * 只做 M1（schema + 类型/编码核心）：本迁移**不含 API / 读模型 / 事件投影 /
--     set_custom_field**（M2–M5 另行落地），不 ALTER 任何既有表、不动 legacy 旧表的形状。
--
-- 口径：
--   * ``field_defs``：``field_id`` 为 ``fld_<16 hex>``（服务端生成）；``key`` 小写字母 /
--     数字 / 下划线（``^[a-z][a-z0-9_]{1,39}$``，写侧校验）；``value_type`` 十一值闭集；
--     ``applies_to`` 四值闭集（``issue|task|both|identity``，``identity`` 仅 #442 Stage 2）；
--     ``required_at`` 五值闭集（绑定迁移 effect，不绑定内置状态名）；``visibility``
--     两值闭集（``project|managers``）；``default_json`` 空串 = 无默认值。
--     唯一性落在**部分唯一索引** ``(project_id, key) WHERE archived_at_ms IS NULL``：
--     归档后同 key 可重建，旧归档定义仍可读历史。
--   * ``field_values``：主键 ``(field_id, entity_type, entity_id)``；``entity_type``
--     三值 CHECK（``issue|task|identity``）；``value_json`` 是**稳定编码真源**，
--     ``value_num`` / ``value_text`` 只是类型化索引（过滤与排序走它们）。空值 = 删行，
--     **不存 NULL 值的行**。``field_id`` 外键 → ``field_defs(field_id) ON DELETE CASCADE``
--     （项目删除 / 字段定义删除不留孤儿值行）。
--   * ``field_events``：append-only（``BEFORE UPDATE`` / ``BEFORE DELETE`` 触发器
--     ``RAISE(ABORT)``）；``action`` 五值闭集（``def_create|def_update|def_archive|
--     set|clear``）；``entity_type`` 允许空串 = **定义事件**（无实体），非空 = 值事件。
--     **不给 field_id / entity_id 挂外键**：事件历史必须比字段 / 项目活得更久
--     （审计保留，同 067 的 ``automation_runs`` 与 ``domain_events``）——
--     因此删项目后 ``field_events`` 行**故意保留**，不是孤儿。
--   * 时间一律毫秒整数（``*_at_ms``），由写入方显式赋值（不依赖列默认值）。
--
-- legacy ``project_field_defs`` 复制映射（设计 §2.5）：
--   * ``type`` 五值（string|number|bool|enum|date）同名映射为 ``value_type``；
--   * ``required=1 → required_at='create'``；``required=0 → required_at='none'``；
--   * ``label = key``；``applies_to='issue'``；``visibility='project'``；
--     ``editable_roles_json`` 取默认 ``["owner","maintainer","developer"]``；
--     ``created_by='migration'``；``default_json=''``；``enum_json`` 原样带过；
--     ``created_at_ms`` 原样带过（``updated_at_ms=0`` / ``updated_by=''`` / ``revision=1``）。
--   * 旧表保留但不再写入：不改名、不建同名 view（设计 §2.5）。
--   * ``schema_flags.custom_fields_v1`` 守住一次性：已置位 ⇒ 不重放复制。
--
-- 幂等 / 升级窗口安全：
--   * 建表 / 索引 / 触发器一律 IF NOT EXISTS；本迁移只在**标记未置位**时复制一次
--     （复制语句自带 ``NOT EXISTS`` 守卫，重复执行不重复插入）。
--   * 🔴 生产 flow.db 不跑 MigrationRunner：运行时由 ``flow/db.py::ensure_schema()`` 自愈
--     （表走 RUNTIME_REQUIRED_TABLES + 同构 DDL，复制走 ``_ensure_custom_fields`` +
--     schema_flags 标记）。本文件是同一件事的可审阅契约与 repair 基线 ——
--     **改一处要改两处**（DDL 与 db.py 逐字一致）。

-- ── 定义层 · field_defs（新真源；legacy project_field_defs 不再写入）──────────
CREATE TABLE IF NOT EXISTS field_defs (
  field_id            TEXT PRIMARY KEY,
  project_id          TEXT NOT NULL,
  key                 TEXT NOT NULL,
  label               TEXT NOT NULL,
  description         TEXT NOT NULL DEFAULT '',
  value_type          TEXT NOT NULL CHECK (value_type IN ('string','text','integer','number','bool','date','datetime','enum','multi_enum','user','url')),
  applies_to          TEXT NOT NULL DEFAULT 'issue' CHECK (applies_to IN ('issue','task','both','identity')),
  required_at         TEXT NOT NULL DEFAULT 'none' CHECK (required_at IN ('none','create','start','resolve','confirm')),
  default_json        TEXT NOT NULL DEFAULT '',
  validation_json     TEXT NOT NULL DEFAULT '{}',
  enum_json           TEXT NOT NULL DEFAULT '[]',
  visibility          TEXT NOT NULL DEFAULT 'project' CHECK (visibility IN ('project','managers')),
  editable_roles_json TEXT NOT NULL DEFAULT '["owner","maintainer","developer"]',
  archived_at_ms      INTEGER,
  created_by          TEXT NOT NULL DEFAULT '',
  created_at_ms       INTEGER NOT NULL DEFAULT 0,
  updated_by          TEXT NOT NULL DEFAULT '',
  updated_at_ms       INTEGER NOT NULL DEFAULT 0,
  revision            INTEGER NOT NULL DEFAULT 1,
  FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);

-- 活跃字段的 key 唯一；归档后同 key 可重建（旧归档定义仍可读历史）
CREATE UNIQUE INDEX IF NOT EXISTS idx_field_defs_active_key
  ON field_defs(project_id, key) WHERE archived_at_ms IS NULL;

-- ── 值层 · field_values（空值 = 删行，不存 NULL 值的行）────────────────────
CREATE TABLE IF NOT EXISTS field_values (
  field_id      TEXT NOT NULL,
  entity_type   TEXT NOT NULL CHECK (entity_type IN ('issue','task','identity')),
  entity_id     TEXT NOT NULL,
  value_json    TEXT NOT NULL,
  value_num     NUMERIC,
  value_text    TEXT,
  revision      INTEGER NOT NULL DEFAULT 1,
  updated_by    TEXT NOT NULL DEFAULT '',
  updated_at_ms INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (field_id, entity_type, entity_id),
  FOREIGN KEY (field_id) REFERENCES field_defs(field_id) ON DELETE CASCADE
);

-- 类型化索引（过滤 / 排序走 value_num 与 value_text，避免字符串比较）
CREATE INDEX IF NOT EXISTS idx_field_values_num
  ON field_values(field_id, value_num);
CREATE INDEX IF NOT EXISTS idx_field_values_text
  ON field_values(field_id, value_text);
CREATE INDEX IF NOT EXISTS idx_field_values_entity
  ON field_values(entity_type, entity_id);

-- ── 事件层 · field_events（append-only；定义变更与值变更都写）─────────────────
CREATE TABLE IF NOT EXISTS field_events (
  event_id        TEXT PRIMARY KEY,
  field_id        TEXT NOT NULL,
  entity_type     TEXT NOT NULL DEFAULT '' CHECK (entity_type IN ('','issue','task','identity')),
  entity_id       TEXT NOT NULL DEFAULT '',
  action          TEXT NOT NULL CHECK (action IN ('def_create','def_update','def_archive','set','clear')),
  old_value_json  TEXT NOT NULL DEFAULT '',
  new_value_json  TEXT NOT NULL DEFAULT '',
  actor_uid       TEXT NOT NULL DEFAULT '',
  actor_kind      TEXT NOT NULL DEFAULT '',
  request_id      TEXT NOT NULL DEFAULT '',
  created_at_ms   INTEGER NOT NULL DEFAULT 0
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

-- ── 一次性：legacy project_field_defs → field_defs（schema_flags.custom_fields_v1）──
-- 标记已置位 ⇒ 本段不复制（重复执行 / 运维 repair 安全）；未置位才按 §2.5 映射复制一次。
CREATE TABLE IF NOT EXISTS schema_flags (
  name       TEXT PRIMARY KEY,
  applied_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

INSERT INTO field_defs (
  field_id, project_id, key, label, description, value_type, applies_to, required_at,
  default_json, validation_json, enum_json, visibility, editable_roles_json,
  archived_at_ms, created_by, created_at_ms, updated_by, updated_at_ms, revision
)
SELECT
  'fld_' || lower(hex(randomblob(8))),
  p.project_id,
  p.key,
  p.key,
  '',
  p.type,
  'issue',
  CASE WHEN p.required = 1 THEN 'create' ELSE 'none' END,
  '',
  '{}',
  COALESCE(p.enum_json, '[]'),
  'project',
  '["owner","maintainer","developer"]',
  NULL,
  'migration',
  COALESCE(p.created_at_ms, 0),
  '',
  0,
  1
FROM project_field_defs p
WHERE p.type IN ('string','number','bool','enum','date')
  AND NOT EXISTS (SELECT 1 FROM schema_flags WHERE name = 'custom_fields_v1')
  AND NOT EXISTS (
    SELECT 1 FROM field_defs f
     WHERE f.project_id = p.project_id AND f.key = p.key AND f.archived_at_ms IS NULL
  );

INSERT OR IGNORE INTO schema_flags (name) VALUES ('custom_fields_v1');
