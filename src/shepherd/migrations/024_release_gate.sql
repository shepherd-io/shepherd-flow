-- 发布门禁 · 可选层（默认关闭）· 迁移编号 024（023 是核心层）
--
-- 对应设计：docs/design/api-and-state-integrity.md §9
-- 对应契约：docs/contracts/release-gate.md
-- 可执行副本：docs/contracts/release-gate-schema.sql
--
-- requires-table: flow_stories
--
-- 🔴 运行时由 ensure_schema 落地：本文件是**可审阅的契约与 repair 基线**；生产
--    ``flow.db`` 不跑 MigrationRunner，这两张表与两个触发器由
--    ``src/shepherd/flow/db.py::_ensure_state_integrity_schema()`` 在运行时幂等补齐
--    （同 migrations/020 的口径）。**改本文件必须同步改那里**。
--    ensure_schema 侧同样**不插任何 gate_policy 行**（空表 = 全关）。
--
-- 🔴 执行本文件**不会改变任何现有行为**：
--    只有 gate_policy 里存在 enforce=1 的行时，触发器才会生效；
--    没有 policy 行 ⇒ WHEN 子句不成立 ⇒ 触发器形同不存在。
--
-- 为什么单独成文件：
--   核心 schema（state_integrity_schema）是纯增量，装完对现有行为零影响；
--   门禁一旦默认生效，存量「已完成但未验收」的 Story 会立刻无法归档。
--   把开关做成数据行而不是编译期常量，才能既保证默认安全，又不必重启切换。

-- ─────────────────────────────────────────────────────────────
-- 一、开关：按项目生效，project_id = '' 表示全局
-- ─────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS gate_policy (
  project_id    TEXT PRIMARY KEY,
  enforce       INTEGER NOT NULL DEFAULT 0 CHECK (enforce IN (0,1)),
  updated_at_ms INTEGER NOT NULL,
  updated_by    TEXT NOT NULL
);

-- 刻意**不插入默认行**：空表 = 全关。

-- ─────────────────────────────────────────────────────────────
-- 二、门禁凭证
-- ─────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS gate_tokens (
  token           TEXT PRIMARY KEY,
  story_id        TEXT NOT NULL,
  action          TEXT NOT NULL CHECK (action IN ('complete','archive')),
  issued_by       TEXT NOT NULL,
  issued_at_ms    INTEGER NOT NULL,
  expires_at_ms   INTEGER NOT NULL,
  consumed_at_ms  INTEGER,
  override_reason TEXT NOT NULL DEFAULT ''      -- 非空 = 人类覆盖，必须留痕
);
CREATE INDEX IF NOT EXISTS idx_gt_story ON gate_tokens(story_id, action);
CREATE INDEX IF NOT EXISTS idx_gt_open
  ON gate_tokens(story_id, action, expires_at_ms)
  WHERE consumed_at_ms IS NULL;

-- ─────────────────────────────────────────────────────────────
-- 三、触发器：只在对应项目启用时拦截
-- ─────────────────────────────────────────────────────────────

DROP TRIGGER IF EXISTS trg_story_archive_gate;
CREATE TRIGGER trg_story_archive_gate
BEFORE UPDATE OF status ON flow_stories
WHEN NEW.status = 'archived'
 AND COALESCE(OLD.status,'') != 'archived'
 AND EXISTS (
   SELECT 1 FROM gate_policy p
    WHERE p.enforce = 1 AND p.project_id IN (NEW.project_id, '')
 )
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

DROP TRIGGER IF EXISTS trg_story_complete_gate;
CREATE TRIGGER trg_story_complete_gate
BEFORE UPDATE OF status ON flow_stories
WHEN NEW.status = 'done'
 AND COALESCE(OLD.status,'') != 'done'
 AND EXISTS (
   SELECT 1 FROM gate_policy p
    WHERE p.enforce = 1 AND p.project_id IN (NEW.project_id, '')
 )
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
-- 四、启用与回滚
--
--   启用（只对某个项目）：
--     INSERT INTO gate_policy(project_id, enforce, updated_at_ms, updated_by)
--     VALUES ('<project id>', 1, <ms>, '<who>')
--     ON CONFLICT(project_id) DO UPDATE SET enforce=1, updated_at_ms=<ms>, updated_by='<who>';
--
--   回滚（立即失效，不需要重启）：
--     UPDATE gate_policy SET enforce=0 WHERE project_id='<project id>';
--
--   观察期：先把 enforce 置 1 但把 release_gate 的调用方设为「只记录不阻断」，
--   再切阻断。判据与步骤见 docs/design/api-and-state-integrity.md §9.5。
--
--   ⚠️ 回滚时已签发的 token 不作废，但它只在 5 分钟内有效，且触发器已不再检查。
-- ─────────────────────────────────────────────────────────────
