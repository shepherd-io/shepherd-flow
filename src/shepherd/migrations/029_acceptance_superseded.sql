-- 批 D · 验收取代语义（acceptance_tasks.state 增加 superseded）
--
-- 对应设计：docs/design/api-and-state-integrity.md §8（交付与独立验收）
--           + 2026-11-25 设计裁定「保留两步形态，把『卡住』改成『可取代』」
-- 对应契约：docs/contracts/state-integrity-schema.sql（acceptance_tasks 一节）
--
-- requires-table: acceptance_tasks, delivery_manifests
--
-- 为什么需要：同一份交付允许**重新建**一次验收（两步接口 POST /v1/deliveries/{id}/acceptances）。
-- 取代做法是先把旧的未完成验收行标 superseded，再插新行 —— idx_at_open 因此**不必删**
-- （同一交付仍至多一条 open），第二次验收也不会被永久锁在 409 上。
-- 023 的 CHECK 只允许 open/in_review/done/cancelled，所以这里重建一次表把新值加进去。
--
-- 🔴 运行时由 ensure_schema 自愈：生产 flow.db **不跑** MigrationRunner，本文件是
--    可审阅的契约与 repair 基线；同一段重建逻辑在
--    src/shepherd/flow/db.py::_ensure_acceptance_state_superseded()（按 sqlite_master
--    里的 DDL 判断是否已带新值）。**改本文件必须同步改那里**（同 020/023 的口径）。
--    新库则由 ensure_schema 的 CREATE TABLE 直接带新 CHECK。
--
-- 重建步骤（SQLite 不能 ALTER CHECK）：建新表 → 按列名搬数据 → 删旧表 → 改名 →
-- 重建两个索引与 trg_verdict_immutable。每一步都是独立语句，DROP 之前数据已在新表里；
-- 开头 DROP IF EXISTS 让失败重跑不留残骸（MigrationRunner 逐语句执行）。

-- 重建期间关掉 FK 校验（SQLite 官方对「重建表」的建议）：这里**只搬不改**，
-- 不该因为存量的孤儿行让升级失败。PRAGMA 在事务内是空操作 ⇒ 必须是第一条语句
-- （其后 INSERT 会开启隐式事务）。MigrationRunner 每个迁移一条短连接，无需还原。
PRAGMA foreign_keys=OFF;

DROP TABLE IF EXISTS acceptance_tasks__new;

CREATE TABLE acceptance_tasks__new (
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

INSERT INTO acceptance_tasks__new
  (acceptance_id, delivery_id, criteria_version, assignee_uid, state, verdict,
   self_review, evidence_json, created_at_ms, decided_at_ms)
SELECT acceptance_id, delivery_id, criteria_version, assignee_uid, state, verdict,
       self_review, evidence_json, created_at_ms, decided_at_ms
  FROM acceptance_tasks;

DROP TABLE acceptance_tasks;

ALTER TABLE acceptance_tasks__new RENAME TO acceptance_tasks;

-- 一份交付同时只能有一条未完成的验收（superseded 不在其中 ⇒ 取代后立刻腾位）
CREATE UNIQUE INDEX IF NOT EXISTS idx_at_open
  ON acceptance_tasks(delivery_id) WHERE state IN ('open','in_review');
CREATE INDEX IF NOT EXISTS idx_at_assignee ON acceptance_tasks(assignee_uid, state);

-- 结论不可覆盖：退回后再验是**新一行**，不是改旧行
CREATE TRIGGER IF NOT EXISTS trg_verdict_immutable
BEFORE UPDATE OF verdict ON acceptance_tasks
WHEN OLD.verdict IS NOT NULL AND NEW.verdict IS NOT NULL AND NEW.verdict != OLD.verdict
BEGIN SELECT RAISE(ABORT, 'verdict is immutable; create a new acceptance attempt'); END;
