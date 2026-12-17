-- 044 · 子智能体分支与可恢复运行：schema + 交付验收泛化（S0，纯增量）
--
-- 对应设计：docs/design/agent-branches.md（§2–§4）
--   · 新增 agent_runs / agent_branches / agent_branch_merges /
--     agent_attempts / agent_checkpoints / agent_effects / agent_events
--   · 重建 delivery_manifests：允许 task_id 为空，新增 source_kind / agent_run_id /
--     branch_id / base_commit / snapshot_commit / head_commit / patch_digest /
--     env_fingerprint_json / context_delta_ref
--   · 重建 acceptance_tasks：新增 assignee_kind / assignee_ref / grant_json
--
-- requires-table: flow_tasks, delivery_manifests, acceptance_tasks
--
-- 🔴 运行时由 ensure_schema 落地：生产 flow.db **不跑** MigrationRunner，本文件是
--    可审阅的契约与 repair 基线；同一套 DDL 在 src/shepherd/flow/db.py 的
--    `_ensure_state_integrity_schema()` / `_ensure_agent_branch_schema()` 里有一份
--    （**改一处要改两处**，同 020/023/029 的口径）。
--
-- 幂等性：
--   · 新表/索引/触发器一律 IF NOT EXISTS；
--   · 交付与验收是「建新表 → 按列名搬数据 → 删旧表 → 改名 → 重建索引/触发器」；
--     开头 DROP IF EXISTS `<t>__new` 让失败重跑不留残骸；重复执行会把新表再搬一遍
--     （旧列名兼容，新列走默认值），不报错、不丢行。
--   · 重建期间关掉 FK 校验（SQLite 官方对重建表的建议）：这里只搬不改，不该因为
--     存量孤儿行让升级失败。PRAGMA 在事务内是空操作 ⇒ 必须是第一条语句。
--   · 外键引用 agent_runs 的列要求 agent_runs 先建出来（本文件顺序即此）。
PRAGMA foreign_keys=OFF;

-- ═════════════════════════════════════════════════════════════
-- 一、agent_branches（子智能体分支 = 合回单位）
-- ═════════════════════════════════════════════════════════════
CREATE TABLE IF NOT EXISTS agent_branches (
  branch_id              TEXT PRIMARY KEY,             -- ab_ + ULID
  name                   TEXT NOT NULL DEFAULT '',
  project_id             TEXT,
  base_branch_id         TEXT,                         -- 空 = 项目主干
  base_commit            TEXT NOT NULL DEFAULT '',
  base_snapshot_commit   TEXT NOT NULL DEFAULT '',
  base_checkpoint_id     TEXT,
  base_context_digest    TEXT NOT NULL DEFAULT '',
  base_preset_id         TEXT NOT NULL DEFAULT '',
  preset_generation      INTEGER NOT NULL DEFAULT 0,
  profile_id             TEXT,
  file_scope_json        TEXT NOT NULL DEFAULT '[]',
  workspace_ref          TEXT NOT NULL DEFAULT '',
  state                  TEXT NOT NULL DEFAULT 'open'
                         CHECK (state IN ('open','submitted','changes_requested','accepted',
                                          'conflicted','merged','discarded')),
  current_run_id         TEXT,
  head_commit            TEXT NOT NULL DEFAULT '',
  acceptance_state       TEXT NOT NULL DEFAULT 'not_required'
                         CHECK (acceptance_state IN ('not_required','pending','accepted',
                                                     'rejected','superseded')),
  accepted_head_commit   TEXT NOT NULL DEFAULT '',
  accepted_patch_digest  TEXT NOT NULL DEFAULT '',
  merged_head_commit     TEXT NOT NULL DEFAULT '',
  merge_target_ref       TEXT NOT NULL DEFAULT '',
  coordination_mode      TEXT NOT NULL DEFAULT 'solo'
                         CHECK (coordination_mode IN ('solo','team')),
  issue_id               TEXT,
  task_id                TEXT,
  env_recipe_ref         TEXT NOT NULL DEFAULT '',
  created_by_uid         TEXT NOT NULL DEFAULT '',
  created_by_run_id      TEXT,
  created_at_ms          INTEGER NOT NULL,
  updated_at_ms          INTEGER NOT NULL,
  version                INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_ab_state_project
  ON agent_branches(state, project_id);
CREATE INDEX IF NOT EXISTS idx_ab_created_page
  ON agent_branches(created_at_ms, branch_id);
CREATE INDEX IF NOT EXISTS idx_ab_creator
  ON agent_branches(created_by_uid, created_at_ms);
CREATE INDEX IF NOT EXISTS idx_ab_base
  ON agent_branches(base_branch_id);

-- ═════════════════════════════════════════════════════════════
-- 二、agent_runs（一次可恢复的智能体执行：cron / subagent / manual）
--     基础列 + 分支 / 角色 / route / context 扩展列
-- ═════════════════════════════════════════════════════════════
CREATE TABLE IF NOT EXISTS agent_runs (
  run_id                 TEXT PRIMARY KEY,             -- ar_ + ULID
  kind                   TEXT NOT NULL
                         CHECK (kind IN ('cron','subagent','manual')),
  trigger_kind           TEXT NOT NULL
                         CHECK (trigger_kind IN ('scheduled','manual','subagent','retry','resume')),
  mode                   TEXT NOT NULL DEFAULT 'live'
                         CHECK (mode IN ('live','dry_run')),
  parent_run_id          TEXT,
  root_run_id            TEXT NOT NULL,
  depth                  INTEGER NOT NULL DEFAULT 0,
  spawn_key              TEXT,
  owner_profile          TEXT NOT NULL DEFAULT '',
  owner_uid              TEXT NOT NULL DEFAULT '',
  project_id             TEXT,
  source_job_id          TEXT,
  source_task_id         TEXT,
  source_run_id          TEXT,
  status                 TEXT NOT NULL DEFAULT 'queued'
                         CHECK (status IN ('queued','running','waiting','interrupted',
                                           'succeeded','failed','cancelled')),
  version                INTEGER NOT NULL DEFAULT 1,
  active_attempt_id      TEXT,
  current_checkpoint_id  TEXT,
  definition_digest      TEXT NOT NULL DEFAULT '',
  budget_json            TEXT NOT NULL DEFAULT '{}',
  used_json              TEXT NOT NULL DEFAULT '{}',
  acceptance_state       TEXT NOT NULL DEFAULT 'not_required'
                         CHECK (acceptance_state IN ('not_required','pending','accepted',
                                                     'rejected','superseded')),
  acceptance_ref         TEXT NOT NULL DEFAULT '',
  escalation_state       TEXT NOT NULL DEFAULT 'off'
                         CHECK (escalation_state IN ('off','open','resolved','suppressed')),
  escalation_issue_id    TEXT NOT NULL DEFAULT '',
  cancel_requested_at_ms INTEGER,
  paused_at_ms           INTEGER,
  waiting_reason         TEXT NOT NULL DEFAULT ''
                         CHECK (waiting_reason IN ('','needs_input','approval','budget_exhausted')),
  last_heartbeat_at_ms   INTEGER,
  error_code             TEXT NOT NULL DEFAULT '',
  error_summary          TEXT NOT NULL DEFAULT '',
  created_at_ms          INTEGER NOT NULL,
  started_at_ms          INTEGER,
  ended_at_ms            INTEGER,
  created_by_uid         TEXT NOT NULL DEFAULT '',
  request_id             TEXT NOT NULL DEFAULT '',
  -- 子智能体分支扩展（v3 §5）
  branch_id              TEXT,
  role                   TEXT NOT NULL DEFAULT 'executor',   -- executor / reviewer / merger …
  review_of_branch_id    TEXT,
  route_id               TEXT NOT NULL DEFAULT '',
  route_kind             TEXT NOT NULL DEFAULT ''
                         CHECK (route_kind IN ('','builtin','profile','adhoc')),
  route_snapshot_json    TEXT NOT NULL DEFAULT '{}',
  overrides_json         TEXT NOT NULL DEFAULT '{}',
  llm_provider           TEXT NOT NULL DEFAULT '',
  llm_model              TEXT NOT NULL DEFAULT '',
  context_mode           TEXT NOT NULL DEFAULT ''
                         CHECK (context_mode IN ('','spawn','fork')),
  context_manifest_json  TEXT NOT NULL DEFAULT '{}',
  FOREIGN KEY (branch_id) REFERENCES agent_branches(branch_id) ON DELETE SET NULL
);
-- 子 run 幂等：同一父 run 下同一个 spawn_key 只能有一个孩子
CREATE UNIQUE INDEX IF NOT EXISTS idx_ar_spawn_key
  ON agent_runs(parent_run_id, spawn_key)
  WHERE parent_run_id IS NOT NULL AND spawn_key IS NOT NULL AND spawn_key != '';
CREATE INDEX IF NOT EXISTS idx_ar_parent
  ON agent_runs(parent_run_id, created_at_ms);
CREATE INDEX IF NOT EXISTS idx_ar_branch
  ON agent_runs(branch_id, created_at_ms);
CREATE INDEX IF NOT EXISTS idx_ar_owner
  ON agent_runs(owner_uid, created_at_ms);

-- ═════════════════════════════════════════════════════════════
-- 三、agent_branch_merges（rebase 合回记录）
-- ═════════════════════════════════════════════════════════════
CREATE TABLE IF NOT EXISTS agent_branch_merges (
  merge_id               TEXT PRIMARY KEY,             -- abm_ + ULID
  branch_id              TEXT NOT NULL,
  target_ref             TEXT NOT NULL DEFAULT '',
  target_old_commit      TEXT NOT NULL DEFAULT '',
  target_new_commit      TEXT NOT NULL DEFAULT '',
  base_commit            TEXT NOT NULL DEFAULT '',
  pre_rebase_head        TEXT NOT NULL DEFAULT '',
  rebased_head           TEXT NOT NULL DEFAULT '',
  strategy               TEXT NOT NULL DEFAULT 'rebase' CHECK (strategy IN ('rebase')),
  status                 TEXT NOT NULL
                         CHECK (status IN ('applied','conflict','failed','revalidation_required')),
  conflict_files_json    TEXT NOT NULL DEFAULT '[]',
  post_rebase_verify_ref TEXT NOT NULL DEFAULT '',
  acceptance_id          TEXT NOT NULL DEFAULT '',
  actor_uid              TEXT NOT NULL DEFAULT '',
  request_id             TEXT NOT NULL DEFAULT '',
  created_at_ms          INTEGER NOT NULL,
  FOREIGN KEY (branch_id) REFERENCES agent_branches(branch_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_abm_branch
  ON agent_branch_merges(branch_id, created_at_ms);

-- ═════════════════════════════════════════════════════════════
-- 四、agent_attempts（attempt 历史 append-only；每 run 至多一个 active）
-- ═════════════════════════════════════════════════════════════
CREATE TABLE IF NOT EXISTS agent_attempts (
  attempt_id             TEXT PRIMARY KEY,             -- ara_ + ULID
  run_id                 TEXT NOT NULL,
  attempt_no             INTEGER NOT NULL,
  status                 TEXT NOT NULL DEFAULT 'active'
                         CHECK (status IN ('active','succeeded','failed','interrupted',
                                           'stale','cancelled')),
  trigger_kind           TEXT NOT NULL DEFAULT 'start'
                         CHECK (trigger_kind IN ('start','resume','reclaim')),
  worker_id              TEXT NOT NULL DEFAULT '',
  lease_expires_at_ms    INTEGER,
  heartbeat_at_ms        INTEGER,
  started_at_ms          INTEGER NOT NULL,
  ended_at_ms            INTEGER,
  resume_from_checkpoint_id TEXT,
  resume_request_id      TEXT,
  error_code             TEXT NOT NULL DEFAULT '',
  error_summary          TEXT NOT NULL DEFAULT '',
  UNIQUE (run_id, attempt_no),
  FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_aa_active
  ON agent_attempts(run_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_aa_run_status
  ON agent_attempts(run_id, status);
CREATE INDEX IF NOT EXISTS idx_aa_lease
  ON agent_attempts(status, lease_expires_at_ms);

-- ═════════════════════════════════════════════════════════════
-- 五、agent_checkpoints（恢复边界；只有 verified 可 resume）
-- ═════════════════════════════════════════════════════════════
CREATE TABLE IF NOT EXISTS agent_checkpoints (
  checkpoint_id          TEXT PRIMARY KEY,             -- acp_ + ULID
  run_id                 TEXT NOT NULL,
  attempt_id             TEXT NOT NULL DEFAULT '',
  seq                    INTEGER NOT NULL,
  step_key               TEXT NOT NULL DEFAULT '',
  kind                   TEXT NOT NULL CHECK (kind IN ('step','effect','manual','dry_run')),
  status                 TEXT NOT NULL DEFAULT 'prepared'
                         CHECK (status IN ('prepared','verified','invalid')),
  state_json             TEXT NOT NULL DEFAULT '{}',
  state_ref              TEXT NOT NULL DEFAULT '',
  state_digest           TEXT NOT NULL DEFAULT '',
  definition_digest      TEXT NOT NULL DEFAULT '',
  idempotency_key        TEXT NOT NULL DEFAULT '',
  created_at_ms          INTEGER NOT NULL,
  verified_at_ms         INTEGER,
  verified_by_uid        TEXT NOT NULL DEFAULT '',
  UNIQUE (run_id, seq),
  FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_acp_run_idem
  ON agent_checkpoints(run_id, idempotency_key)
  WHERE idempotency_key != '';
CREATE INDEX IF NOT EXISTS idx_acp_run_status
  ON agent_checkpoints(run_id, status, seq);

-- ═════════════════════════════════════════════════════════════
-- 六、agent_effects（外部副作用意图 / 结果；unknown 必须先对账）
-- ═════════════════════════════════════════════════════════════
CREATE TABLE IF NOT EXISTS agent_effects (
  effect_id              TEXT PRIMARY KEY,             -- aef_ + ULID
  run_id                 TEXT NOT NULL,
  checkpoint_id          TEXT,
  step_key               TEXT NOT NULL DEFAULT '',
  effect_key             TEXT NOT NULL,
  kind                   TEXT NOT NULL DEFAULT '',
  target_ref             TEXT NOT NULL DEFAULT '',
  status                 TEXT NOT NULL DEFAULT 'intent'
                         CHECK (status IN ('intent','confirmed','not_applied','unknown')),
  idempotency_key        TEXT NOT NULL DEFAULT '',
  evidence_ref           TEXT NOT NULL DEFAULT '',
  reconciled_by_uid      TEXT NOT NULL DEFAULT '',
  reconciled_at_ms       INTEGER,
  created_at_ms          INTEGER NOT NULL,
  updated_at_ms          INTEGER NOT NULL,
  UNIQUE (run_id, effect_key),
  FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_aef_run_state
  ON agent_effects(run_id, status);

-- ═════════════════════════════════════════════════════════════
-- 七、agent_events（run 事件流 · append-only）
-- ═════════════════════════════════════════════════════════════
CREATE TABLE IF NOT EXISTS agent_events (
  event_id               TEXT PRIMARY KEY,             -- aev_ + ULID
  run_id                 TEXT NOT NULL,
  seq                    INTEGER NOT NULL,
  event_type             TEXT NOT NULL,
  actor_uid              TEXT NOT NULL DEFAULT '',
  payload_json           TEXT NOT NULL DEFAULT '{}',
  created_at_ms          INTEGER NOT NULL,
  UNIQUE (run_id, seq),
  FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_aev_run
  ON agent_events(run_id, seq);

CREATE TRIGGER IF NOT EXISTS trg_agent_events_no_update
BEFORE UPDATE ON agent_events
BEGIN SELECT RAISE(ABORT, 'agent_events is append-only'); END;

CREATE TRIGGER IF NOT EXISTS trg_agent_events_no_delete
BEFORE DELETE ON agent_events
BEGIN SELECT RAISE(ABORT, 'agent_events is append-only'); END;

-- ═════════════════════════════════════════════════════════════
-- 八、delivery_manifests：泛化（task 交付 + agent run handoff 共用一张表）
--     · task_id 允许为空（旧 task 交付语义不变）
--     · 唯一性按来源分别约束：
--         task 交付   → (task_id, manifest_digest) WHERE state NOT IN ('superseded')
--         agent run   → (agent_run_id, manifest_digest) WHERE state NOT IN ('superseded')
-- ═════════════════════════════════════════════════════════════
DROP TABLE IF EXISTS delivery_manifests__new;

CREATE TABLE delivery_manifests__new (
  delivery_id            TEXT PRIMARY KEY,
  source_kind            TEXT NOT NULL DEFAULT 'task_delivery'
                         CHECK (source_kind IN ('task_delivery','agent_run')),
  task_id                TEXT,
  run_id                 TEXT NOT NULL DEFAULT '',
  claim_id               TEXT NOT NULL DEFAULT '',
  fence                  INTEGER NOT NULL DEFAULT 0,
  artifacts_json         TEXT NOT NULL,
  env_json               TEXT NOT NULL DEFAULT '{}',
  commands_json          TEXT NOT NULL DEFAULT '[]',
  manifest_digest        TEXT NOT NULL,
  evidence_level         TEXT NOT NULL DEFAULT 'verified'
                         CHECK (evidence_level IN ('verified','declared')),
  submitted_by_uid       TEXT NOT NULL,
  submitted_at_ms        INTEGER NOT NULL,
  state                  TEXT NOT NULL DEFAULT 'submitted'
                         CHECK (state IN ('submitted','accepted','rejected','undecidable','superseded')),
  agent_run_id           TEXT,
  branch_id              TEXT,
  base_commit            TEXT NOT NULL DEFAULT '',
  snapshot_commit        TEXT NOT NULL DEFAULT '',
  head_commit            TEXT NOT NULL DEFAULT '',
  patch_digest           TEXT NOT NULL DEFAULT '',
  env_fingerprint_json   TEXT NOT NULL DEFAULT '{}',
  context_delta_ref      TEXT NOT NULL DEFAULT '',
  FOREIGN KEY (task_id) REFERENCES flow_tasks(id) ON DELETE CASCADE,
  FOREIGN KEY (agent_run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
);

INSERT INTO delivery_manifests__new
  (delivery_id, source_kind, task_id, run_id, claim_id, fence, artifacts_json,
   env_json, commands_json, manifest_digest, evidence_level, submitted_by_uid,
   submitted_at_ms, state)
SELECT delivery_id, 'task_delivery', task_id, run_id, claim_id, fence, artifacts_json,
       env_json, commands_json, manifest_digest, evidence_level, submitted_by_uid,
       submitted_at_ms, state
  FROM delivery_manifests;

-- SQLite 不允许 DROP 被别的表触发器体引用着的表（flow_tasks 上的
-- trg_task_no_delete_with_delivery 会读 delivery_manifests）⇒ 先卸下再装回。
DROP TRIGGER IF EXISTS trg_task_no_delete_with_delivery;

DROP TABLE delivery_manifests;

ALTER TABLE delivery_manifests__new RENAME TO delivery_manifests;

CREATE TRIGGER IF NOT EXISTS trg_task_no_delete_with_delivery
BEFORE DELETE ON flow_tasks
WHEN EXISTS (
  SELECT 1 FROM delivery_manifests d
   WHERE d.task_id = OLD.id AND d.state != 'superseded'
)
BEGIN
  SELECT RAISE(ABORT, 'task_has_delivery: archive instead of delete');
END;

-- 旧 task 交付唯一性语义逐字不变
CREATE UNIQUE INDEX IF NOT EXISTS idx_dm_digest
  ON delivery_manifests(task_id, manifest_digest) WHERE state NOT IN ('superseded');
CREATE UNIQUE INDEX IF NOT EXISTS idx_dm_agent_run_digest
  ON delivery_manifests(agent_run_id, manifest_digest)
  WHERE agent_run_id IS NOT NULL AND agent_run_id != '' AND state NOT IN ('superseded');
CREATE INDEX IF NOT EXISTS idx_dm_task
  ON delivery_manifests(task_id, submitted_at_ms);
CREATE INDEX IF NOT EXISTS idx_dm_agent_run
  ON delivery_manifests(agent_run_id, submitted_at_ms);

-- ═════════════════════════════════════════════════════════════
-- 九、acceptance_tasks：验收主体扩展（human / agent + grant）
--     · assignee_uid 保留（旧记录兼容；新 agent 验收写空串）
--     · assignee_kind 空串 = 044 之前的旧行（未分类，读侧不猜）
-- ═════════════════════════════════════════════════════════════
DROP TABLE IF EXISTS acceptance_tasks__new;

CREATE TABLE acceptance_tasks__new (
  acceptance_id          TEXT PRIMARY KEY,
  delivery_id            TEXT NOT NULL,
  criteria_version       TEXT NOT NULL,
  assignee_uid           TEXT NOT NULL DEFAULT '',
  assignee_kind          TEXT NOT NULL DEFAULT ''
                         CHECK (assignee_kind IN ('','human','agent')),
  assignee_ref           TEXT NOT NULL DEFAULT '',
  grant_json             TEXT NOT NULL DEFAULT '{}',
  state                  TEXT NOT NULL DEFAULT 'open'
                         CHECK (state IN ('open','in_review','done','cancelled','superseded')),
  verdict                TEXT CHECK (verdict IN ('pass','reject','undecidable')),
  self_review            INTEGER NOT NULL DEFAULT 0,
  evidence_json          TEXT NOT NULL DEFAULT '{}',
  created_at_ms          INTEGER NOT NULL,
  decided_at_ms          INTEGER,
  FOREIGN KEY (delivery_id) REFERENCES delivery_manifests(delivery_id) ON DELETE CASCADE
);

INSERT INTO acceptance_tasks__new
  (acceptance_id, delivery_id, criteria_version, assignee_uid, assignee_kind,
   state, verdict, self_review, evidence_json, created_at_ms, decided_at_ms)
SELECT acceptance_id, delivery_id, criteria_version, assignee_uid, '',
       state, verdict, self_review, evidence_json, created_at_ms, decided_at_ms
  FROM acceptance_tasks;

DROP TABLE acceptance_tasks;

ALTER TABLE acceptance_tasks__new RENAME TO acceptance_tasks;

CREATE UNIQUE INDEX IF NOT EXISTS idx_at_open
  ON acceptance_tasks(delivery_id) WHERE state IN ('open','in_review');
CREATE INDEX IF NOT EXISTS idx_at_assignee
  ON acceptance_tasks(assignee_uid, state);
CREATE INDEX IF NOT EXISTS idx_at_assignee_ref
  ON acceptance_tasks(assignee_kind, assignee_ref, state);

CREATE TRIGGER IF NOT EXISTS trg_verdict_immutable
BEFORE UPDATE OF verdict ON acceptance_tasks
WHEN OLD.verdict IS NOT NULL AND NEW.verdict IS NOT NULL AND NEW.verdict != OLD.verdict
BEGIN SELECT RAISE(ABORT, 'verdict is immutable; create a new acceptance attempt'); END;
