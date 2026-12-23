-- 状态完整性 · 核心层（**历史基线 023**；可执行副本 = ``src/shepherd/migrations/023_state_integrity.sql``）
--
-- 🕰 **这是历史基线，不是当前权威 schema。** 本文件里的 `flow_stories` / `story_id`
--    已在 2026-11-27 的 Issue 化重构中由**运行时迁移**改名：
--    表 `flow_stories` → `issues`，列 `story_id` → `issue_id`（另有 `story_flow_bindings`
--    → `issue_flow_bindings` 等 7 张表）。当前 schema 一律以
--    `src/shepherd/flow/db.py::ensure_schema()` 为准，本文件只用于审阅「023 当时加了什么」。
--
-- 对应设计：docs/design/api-and-state-integrity.md（表/列名已按 Issue 命名更新）
-- 门禁契约：docs/contracts/release-gate.md（门禁层见 release-gate-schema.sql / 迁移 024）
--
-- ⚠️ 迁移编号：021 / 022 已被 business_lines 占用 ⇒ 核心层是 **023**、门禁层是 **024**。
--    本文件只做增量；门禁默认不生效（gate_policy 空表 ⇒ 触发器 WHEN 恒假）。
--    归档/完成门禁一旦默认生效，存量「已完成但未验收」的 Story 会立即无法归档 ——
--    必须先按 docs/design/api-and-state-integrity.md §9.5 的灰度三步执行。
--
-- 三条纪律（贯穿本文件）：
--   1. 时间一律 INTEGER UTC epoch 毫秒，列名 *_at_ms。不复用现有本地时间字符串列。
--   2. 唯一性尽量落在**部分唯一索引**上，不靠调用方自觉（任务唯一有效领取、Story 唯一有效项目绑定）。
--   3. 门禁尽量落在**触发器**上，让绕过 Python 函数的路径也拦得住。
--
-- 幂等性：ALTER TABLE ... ADD COLUMN 由 MigrationRunner 做存在性预检；
--         其余 DDL 一律 IF NOT EXISTS。

-- ─────────────────────────────────────────────────────────────
-- 一、既有表的扩展列
-- ─────────────────────────────────────────────────────────────

-- 乐观锁版本号。写操作必须 `SET revision = revision + 1 WHERE id = ? AND revision = ?`。
ALTER TABLE flow_stories ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;
ALTER TABLE flow_tasks   ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;

-- 任务级扩展位（上层应用自定义字段；内核不解释）
ALTER TABLE flow_tasks ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}';

-- 任务上"当前被认可的交付"。只有 release_gate 认它，历史 delivery 不覆盖。
ALTER TABLE flow_tasks ADD COLUMN verified_delivery_id TEXT NOT NULL DEFAULT '';

-- Story 上的 project_id 是 story_project_bindings 的**投影**，不是真相。
-- 真相仍在绑定表；由下方触发器同步，用于 (project_id, updated_at) 分页索引。
ALTER TABLE flow_stories ADD COLUMN project_id TEXT NOT NULL DEFAULT '';

-- ─────────────────────────────────────────────────────────────
-- 二、项目成员与角色（四档：reporter / developer / maintainer / owner）
-- ─────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS project_members (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id    TEXT NOT NULL,
  uid           TEXT NOT NULL,
  role          TEXT NOT NULL CHECK (role IN ('reporter','developer','maintainer','owner')),
  granted_by    TEXT NOT NULL,
  granted_at_ms INTEGER NOT NULL,
  revoked_at_ms INTEGER,
  revoked_by    TEXT NOT NULL DEFAULT '',
  FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);
-- 一个人在一个项目里只能有一条有效成员记录
CREATE UNIQUE INDEX IF NOT EXISTS idx_pm_active
  ON project_members(project_id, uid) WHERE revoked_at_ms IS NULL;
CREATE INDEX IF NOT EXISTS idx_pm_uid ON project_members(uid, revoked_at_ms);

-- Owner 授予必须人类二次确认：AI 只能提议
CREATE TABLE IF NOT EXISTS pending_grants (
  id             TEXT PRIMARY KEY,
  project_id     TEXT NOT NULL,
  subject_uid    TEXT NOT NULL,
  target_role    TEXT NOT NULL CHECK (target_role IN ('reporter','developer','maintainer','owner')),
  proposed_by    TEXT NOT NULL,
  reason         TEXT NOT NULL DEFAULT '',
  state          TEXT NOT NULL DEFAULT 'pending'
                 CHECK (state IN ('pending','approved','rejected','expired')),
  created_at_ms  INTEGER NOT NULL,
  decided_at_ms  INTEGER,
  decided_by     TEXT NOT NULL DEFAULT '',
  FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_pg_pending ON pending_grants(state, created_at_ms);

-- 上层应用的扩展字段定义（Owner 维护）
CREATE TABLE IF NOT EXISTS project_field_defs (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id   TEXT NOT NULL,
  key          TEXT NOT NULL,
  type         TEXT NOT NULL CHECK (type IN ('string','number','bool','enum','date')),
  required     INTEGER NOT NULL DEFAULT 0,
  enum_json    TEXT NOT NULL DEFAULT '[]',
  created_at_ms INTEGER NOT NULL,
  FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pfd_key ON project_field_defs(project_id, key);

-- ─────────────────────────────────────────────────────────────
-- 三、任务依赖（需求要求领取时校验依赖，现有表没有依赖边）
-- ─────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS task_dependencies (
  task_id     TEXT NOT NULL,
  depends_on  TEXT NOT NULL,
  created_at_ms INTEGER NOT NULL,
  PRIMARY KEY (task_id, depends_on),
  FOREIGN KEY (task_id) REFERENCES flow_tasks(id) ON DELETE CASCADE,
  FOREIGN KEY (depends_on) REFERENCES flow_tasks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_td_dep ON task_dependencies(depends_on);

-- ─────────────────────────────────────────────────────────────
-- 四、任务领取（唯一有效领取由部分唯一索引保证）
-- ─────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS task_claims (
  claim_id             TEXT PRIMARY KEY,
  task_id              TEXT NOT NULL,
  uid                  TEXT NOT NULL,           -- agent uid
  agent_id             TEXT NOT NULL DEFAULT '',
  fence                INTEGER NOT NULL,        -- per-task 单调，永不复用
  state                TEXT NOT NULL
                       CHECK (state IN ('active','released','expired','revoked','revoked_no_artifact')),
  lease_expires_at_ms  INTEGER NOT NULL,
  created_at_ms        INTEGER NOT NULL,
  released_at_ms       INTEGER,
  release_reason       TEXT NOT NULL DEFAULT '',
  handoff_commit       TEXT NOT NULL DEFAULT '', -- 撤权/改派时的继承基点
  on_behalf_uid        TEXT NOT NULL DEFAULT '', -- 060 · owner 代领时的责任 owner 快照
  FOREIGN KEY (task_id) REFERENCES flow_tasks(id) ON DELETE CASCADE
);
-- 🔴 一个任务同时只能有一条 active 领取
CREATE UNIQUE INDEX IF NOT EXISTS idx_tc_active
  ON task_claims(task_id) WHERE state = 'active';
CREATE INDEX IF NOT EXISTS idx_tc_uid ON task_claims(uid, state);
CREATE INDEX IF NOT EXISTS idx_tc_lease ON task_claims(state, lease_expires_at_ms);

-- ─────────────────────────────────────────────────────────────
-- 五、Run（执行实例）与接管
-- ─────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS runs (
  run_id               TEXT PRIMARY KEY,
  task_id              TEXT NOT NULL,
  claim_id             TEXT NOT NULL,
  fence                INTEGER NOT NULL,
  uid                  TEXT NOT NULL,
  agent_id             TEXT NOT NULL DEFAULT '',
  device_label         TEXT NOT NULL DEFAULT '',  -- 来自 credentials.label，记机器
  branch               TEXT NOT NULL DEFAULT '',
  state                TEXT NOT NULL
                       CHECK (state IN ('running','blocked','cancel_requested','stopped','orphaned','expired')),
  started_at_ms        INTEGER NOT NULL,
  heartbeat_at_ms      INTEGER NOT NULL,
  stop_requested_at_ms INTEGER,
  stop_confirmed_at_ms INTEGER,
  ended_at_ms          INTEGER,
  note                 TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_run_task ON runs(task_id, state);
CREATE INDEX IF NOT EXISTS idx_run_claim ON runs(claim_id);
CREATE INDEX IF NOT EXISTS idx_run_hb ON runs(state, heartbeat_at_ms);

-- ─────────────────────────────────────────────────────────────
-- 六、Git 身份绑定（人类持有 Git 账号；agent 借用）
--     钩子上线前本表可以只建不用，但迁移先落，避免二次改动。
-- ─────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS git_identities (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  gitlab_user      TEXT NOT NULL,                -- GL_USERNAME；运行时唯一可信输入
  human_uid        TEXT NOT NULL,                -- accounts.kind='human'
  email            TEXT NOT NULL DEFAULT '',     -- 仅绑定时核对，运行时不用
  ssh_fingerprint   TEXT NOT NULL DEFAULT '',
  bound_at_ms      INTEGER NOT NULL,
  bound_by         TEXT NOT NULL,
  revoked_at_ms    INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_gi_user
  ON git_identities(gitlab_user) WHERE revoked_at_ms IS NULL;
CREATE INDEX IF NOT EXISTS idx_gi_human ON git_identities(human_uid);

-- 被钩子放行的提交。append-only，只增不删。
CREATE TABLE IF NOT EXISTS pushed_commits (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id         TEXT NOT NULL,
  task_id        TEXT NOT NULL,
  ref            TEXT NOT NULL,
  commit_sha     TEXT NOT NULL,
  parent_sha     TEXT NOT NULL DEFAULT '',
  author_name    TEXT NOT NULL DEFAULT '',
  author_email   TEXT NOT NULL DEFAULT '',
  pusher_uid     TEXT NOT NULL,
  pusher_gitlab  TEXT NOT NULL DEFAULT '',
  fence          INTEGER NOT NULL,
  accepted_at_ms INTEGER NOT NULL,
  hook_version   TEXT NOT NULL DEFAULT '',
  author_mismatch INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pc_run_sha ON pushed_commits(run_id, commit_sha);
CREATE INDEX IF NOT EXISTS idx_pc_task ON pushed_commits(task_id, accepted_at_ms);

-- ─────────────────────────────────────────────────────────────
-- 七、交付与独立验收
-- ─────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS delivery_manifests (
  delivery_id      TEXT PRIMARY KEY,
  task_id          TEXT NOT NULL,
  run_id           TEXT NOT NULL,
  claim_id         TEXT NOT NULL,
  fence            INTEGER NOT NULL,
  -- 交付物是开放集合：git_commit / build / asset / config / external_ref
  artifacts_json   TEXT NOT NULL,               -- [{"kind","uri","sha256","size","lfs_oid"}]
  env_json         TEXT NOT NULL DEFAULT '{}',  -- 工具链指纹
  commands_json    TEXT NOT NULL DEFAULT '[]',  -- 命令 + 退出码 + 输出哈希
  manifest_digest  TEXT NOT NULL,               -- 规范化后 sha256，验收绑定它
  evidence_level   TEXT NOT NULL DEFAULT 'verified'
                   CHECK (evidence_level IN ('verified','declared')),
  submitted_by_uid TEXT NOT NULL,
  submitted_at_ms  INTEGER NOT NULL,
  state            TEXT NOT NULL DEFAULT 'submitted'
                   CHECK (state IN ('submitted','accepted','rejected','undecidable','superseded')),
  FOREIGN KEY (task_id) REFERENCES flow_tasks(id) ON DELETE CASCADE
);
-- 同一任务同一份内容只算一次交付（防止重复提交刷版本）
CREATE UNIQUE INDEX IF NOT EXISTS idx_dm_digest
  ON delivery_manifests(task_id, manifest_digest) WHERE state NOT IN ('superseded');
CREATE INDEX IF NOT EXISTS idx_dm_task ON delivery_manifests(task_id, submitted_at_ms);

CREATE TABLE IF NOT EXISTS acceptance_tasks (
  acceptance_id    TEXT PRIMARY KEY,
  delivery_id      TEXT NOT NULL,
  criteria_version TEXT NOT NULL,               -- 绑定验收标准版本，不是"最新"
  assignee_uid     TEXT NOT NULL,
  state            TEXT NOT NULL DEFAULT 'open'
                   CHECK (state IN ('open','in_review','done','cancelled','superseded')),
  verdict          TEXT CHECK (verdict IN ('pass','reject','undecidable')),
  self_review      INTEGER NOT NULL DEFAULT 0, -- 同 owner：只能当预检，不能推进状态
  evidence_json    TEXT NOT NULL DEFAULT '{}',
  created_at_ms    INTEGER NOT NULL,
  decided_at_ms    INTEGER,
  FOREIGN KEY (delivery_id) REFERENCES delivery_manifests(delivery_id) ON DELETE CASCADE
);
-- 一份交付同时只能有一条未完成的验收
CREATE UNIQUE INDEX IF NOT EXISTS idx_at_open
  ON acceptance_tasks(delivery_id) WHERE state IN ('open','in_review');
CREATE INDEX IF NOT EXISTS idx_at_assignee ON acceptance_tasks(assignee_uid, state);

-- ─────────────────────────────────────────────────────────────
-- 八、发布门禁 → 见 release-gate-schema.sql（默认不启用）
--
--     门禁表与归档/完成触发器**刻意不放在本文件**：
--     本文件是纯增量（加列、加表、加索引），安装后对现有行为零影响；
--     门禁一旦默认生效，存量「已完成但未验收」的 Story 会立刻无法归档。
--     需要启用时另行执行 release-gate-schema.sql，并按项目打开 gate_policy。
-- ─────────────────────────────────────────────────────────────

-- ─────────────────────────────────────────────────────────────
-- 九、审计与幂等
-- ─────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS domain_events (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  occurred_at_ms  INTEGER NOT NULL,
  actor_uid       TEXT NOT NULL DEFAULT '',
  actor_agent     TEXT NOT NULL DEFAULT '',
  on_behalf       TEXT NOT NULL DEFAULT '',
  action          TEXT NOT NULL,
  resource_type   TEXT NOT NULL,
  resource_id     TEXT NOT NULL,
  project_id      TEXT NOT NULL DEFAULT '',
  before_rev      INTEGER,
  after_rev       INTEGER,
  fence           INTEGER,
  request_id      TEXT NOT NULL DEFAULT '',
  idempotency_key TEXT NOT NULL DEFAULT '',
  payload_json    TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_de_resource ON domain_events(resource_type, resource_id, id);
CREATE INDEX IF NOT EXISTS idx_de_project ON domain_events(project_id, id);

CREATE TRIGGER IF NOT EXISTS trg_de_no_update
BEFORE UPDATE ON domain_events
BEGIN SELECT RAISE(ABORT, 'domain_events is append-only'); END;

CREATE TRIGGER IF NOT EXISTS trg_de_no_delete
BEFORE DELETE ON domain_events
BEGIN SELECT RAISE(ABORT, 'domain_events is append-only'); END;

CREATE TABLE IF NOT EXISTS idempotency_keys (
  key            TEXT NOT NULL,
  subject_uid    TEXT NOT NULL,
  method         TEXT NOT NULL,
  path           TEXT NOT NULL,
  body_hash      TEXT NOT NULL,
  status_code    INTEGER NOT NULL DEFAULT 0,
  response_json  TEXT NOT NULL DEFAULT '',
  created_at_ms  INTEGER NOT NULL,
  expires_at_ms  INTEGER NOT NULL,
  PRIMARY KEY (key, subject_uid)
);
CREATE INDEX IF NOT EXISTS idx_ik_expiry ON idempotency_keys(expires_at_ms);

-- 验收结论不可覆盖：退回后再验是**新一行**，不是改旧行
CREATE TRIGGER IF NOT EXISTS trg_verdict_immutable
BEFORE UPDATE OF verdict ON acceptance_tasks
WHEN OLD.verdict IS NOT NULL AND NEW.verdict IS NOT NULL AND NEW.verdict != OLD.verdict
BEGIN SELECT RAISE(ABORT, 'verdict is immutable; create a new acceptance attempt'); END;

-- ─────────────────────────────────────────────────────────────
-- 十、project_id 投影同步（真相仍是 story_project_bindings）
-- ─────────────────────────────────────────────────────────────

CREATE TRIGGER IF NOT EXISTS trg_spb_after_insert
AFTER INSERT ON story_project_bindings
WHEN NEW.unbound_at IS NULL
BEGIN
  UPDATE flow_stories SET project_id = NEW.project_id WHERE id = NEW.story_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_spb_after_unbind
AFTER UPDATE OF unbound_at ON story_project_bindings
WHEN NEW.unbound_at IS NOT NULL
BEGIN
  UPDATE flow_stories
     SET project_id = COALESCE((
           SELECT b.project_id FROM story_project_bindings b
            WHERE b.story_id = NEW.story_id AND b.unbound_at IS NULL
            ORDER BY b.id DESC LIMIT 1), '')
   WHERE id = NEW.story_id;
END;

-- ─────────────────────────────────────────────────────────────
-- 十一、revision 由写入方显式递增（不加触发器）
--
--     命令服务一律 `UPDATE ... SET revision = revision + 1 WHERE id = ? AND revision = ?`。
--     刻意不给存量路径加自增触发器：那会让每一次普通写入多一次 UPDATE（写放大），
--     而存量路径并不需要乐观锁 —— 对单独使用的实例是无谓的行为改变。
--     读接口只在启用门禁的项目上开放时，revision 才有意义。
-- ─────────────────────────────────────────────────────────────

-- ─────────────────────────────────────────────────────────────
-- 十二、分页索引
-- ─────────────────────────────────────────────────────────────

CREATE INDEX IF NOT EXISTS idx_fs_project_page
  ON flow_stories(project_id, updated_at, id);
CREATE INDEX IF NOT EXISTS idx_ft_story_page
  ON flow_tasks(story_id, sequence, id);

-- ─────────────────────────────────────────────────────────────
-- 十三、有交付记录的任务禁止物理删除
--
--     这是**数据条件**触发器，不依赖任何开关：
--     从没产生过交付的 Story 照旧可以 delete（单独使用的实例完全不受影响）；
--     一旦某条任务有了未被顶替的交付，物理删除会连证据一起抹掉 ⇒ 只能归档。
--     注意 delete_story() 先删 flow_tasks，所以守卫挂在这里才拦得住。
-- ─────────────────────────────────────────────────────────────

CREATE TRIGGER IF NOT EXISTS trg_task_no_delete_with_delivery
BEFORE DELETE ON flow_tasks
WHEN EXISTS (
  SELECT 1 FROM delivery_manifests d
   WHERE d.task_id = OLD.id AND d.state != 'superseded'
)
BEGIN
  SELECT RAISE(ABORT, 'task_has_delivery: archive instead of delete');
END;

-- ─────────────────────────────────────────────────────────────
-- 十四、批 4 增量（迁移 026）：软删 + 人类覆盖留痕
--
--     deleted_at_ms            —— 非空 = 已软删（UTC epoch 毫秒）
--     archived_override_reason —— 非空 = 这次归档是人类显式覆盖（永久显示）
--
--     软删只对**已开闸项目**生效；未开闸项目仍走物理删除（行为不变）。
-- ─────────────────────────────────────────────────────────────

ALTER TABLE flow_stories ADD COLUMN deleted_at_ms INTEGER;
ALTER TABLE flow_stories ADD COLUMN archived_override_reason TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_fs_alive_page
  ON flow_stories(project_id, updated_at, id) WHERE deleted_at_ms IS NULL;
CREATE INDEX IF NOT EXISTS idx_fs_deleted
  ON flow_stories(deleted_at_ms) WHERE deleted_at_ms IS NOT NULL;

-- ─────────────────────────────────────────────────────────────
-- 十五、批 D 增量（迁移 029）：验收取代语义
--
--     acceptance_tasks.state 增加 superseded —— 同一交付**重新建**验收时，旧的未完成行
--     标 superseded 再插新行（idx_at_open 保留：同一交付仍至多一条 open）。
--     verdict 仍然不可覆盖；superseded 行没有结论（verdict IS NULL）。
--
--     SQLite 改不了 CHECK ⇒ 该值由「重建表」落地：
--       · 新库：flow/db.py::ensure_schema() 的 CREATE TABLE 直接带新 CHECK；
--       · 存量库：运行时 _ensure_acceptance_state_superseded() 自愈
--                 （可审阅副本 = migrations/029_acceptance_superseded.sql）。
--     本文件的上方 CREATE TABLE 已同步为新 CHECK；此处不再重复可执行 DDL。
-- ─────────────────────────────────────────────────────────────
