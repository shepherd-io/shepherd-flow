-- 状态完整性与发布门禁 · 权威表（草案，不含 Git 钩子）
--
-- 对应设计：docs/design/api-and-state-integrity.md
-- 门禁契约：docs/contracts/release-gate.md
--
-- ⚠️ 本文件当前是**契约草案**，不放在 src/shepherd/migrations/ 下，不会被自动应用。
--    评审通过后改名 021_state_integrity.sql 移入 migrations/。
--    注意：其中的归档/完成触发器一旦生效，存量「已完成但未验收」的 Story 会立即
--    无法归档 —— 必须先按 docs/design/api-and-state-integrity.md §9.5 的灰度三步执行。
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
                   CHECK (state IN ('open','in_review','done','cancelled')),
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
-- 八、门禁：gate_token + 归档触发器
-- ─────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS gate_tokens (
  token           TEXT PRIMARY KEY,
  story_id        TEXT NOT NULL,
  action          TEXT NOT NULL CHECK (action IN ('complete','archive')),
  issued_by       TEXT NOT NULL,
  issued_at_ms    INTEGER NOT NULL,
  expires_at_ms   INTEGER NOT NULL,
  consumed_at_ms  INTEGER,
  override_reason TEXT NOT NULL DEFAULT ''      -- 非空 = 人类 override，必须留痕
);
CREATE INDEX IF NOT EXISTS idx_gt_story ON gate_tokens(story_id, action);

-- 🔴 归档必须持有未消费且未过期的 gate_token。
--    这条触发器让"绕过 release_gate() 直接 UPDATE"也拦得住。
CREATE TRIGGER IF NOT EXISTS trg_story_archive_gate
BEFORE UPDATE OF status ON flow_stories
WHEN NEW.status = 'archived' AND COALESCE(OLD.status,'') != 'archived'
BEGIN
  SELECT RAISE(ABORT, 'gate_blocked: archive requires gate_token')
  WHERE NOT EXISTS (
    SELECT 1 FROM gate_tokens
     WHERE story_id = NEW.id
       AND action = 'archive'
       AND consumed_at_ms IS NULL
       AND expires_at_ms > CAST(strftime('%s','now') AS INTEGER) * 1000
  );
  UPDATE gate_tokens SET consumed_at_ms = CAST(strftime('%s','now') AS INTEGER) * 1000
   WHERE story_id = NEW.id AND action = 'archive' AND consumed_at_ms IS NULL;
END;

-- 完成（status='done'）同样要有 token
CREATE TRIGGER IF NOT EXISTS trg_story_complete_gate
BEFORE UPDATE OF status ON flow_stories
WHEN NEW.status = 'done' AND COALESCE(OLD.status,'') != 'done'
BEGIN
  SELECT RAISE(ABORT, 'gate_blocked: complete requires gate_token')
  WHERE NOT EXISTS (
    SELECT 1 FROM gate_tokens
     WHERE story_id = NEW.id
       AND action = 'complete'
       AND consumed_at_ms IS NULL
       AND expires_at_ms > CAST(strftime('%s','now') AS INTEGER) * 1000
  );
  UPDATE gate_tokens SET consumed_at_ms = CAST(strftime('%s','now') AS INTEGER) * 1000
   WHERE story_id = NEW.id AND action = 'complete' AND consumed_at_ms IS NULL;
END;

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
-- 十一、revision 自动递增（安全网）
--      命令服务应显式 `SET revision = revision + 1 WHERE revision = ?`；
--      这条触发器兜住历史路径（CLI / 飞书工具 / 卡片回调）。
-- ─────────────────────────────────────────────────────────────

CREATE TRIGGER IF NOT EXISTS trg_story_rev
AFTER UPDATE ON flow_stories
WHEN NEW.revision = OLD.revision
BEGIN
  UPDATE flow_stories SET revision = OLD.revision + 1 WHERE id = NEW.id;
END;

CREATE TRIGGER IF NOT EXISTS trg_task_rev
AFTER UPDATE ON flow_tasks
WHEN NEW.revision = OLD.revision
BEGIN
  UPDATE flow_tasks SET revision = OLD.revision + 1 WHERE id = NEW.id;
END;

-- ─────────────────────────────────────────────────────────────
-- 十二、分页索引
-- ─────────────────────────────────────────────────────────────

CREATE INDEX IF NOT EXISTS idx_fs_project_page
  ON flow_stories(project_id, updated_at, id);
CREATE INDEX IF NOT EXISTS idx_ft_story_page
  ON flow_tasks(story_id, sequence, id);
