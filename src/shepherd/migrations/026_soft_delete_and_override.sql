-- 批 4 · 软删与人类覆盖留痕（纯增量，装完对现有行为零影响）
--
-- 对应设计：docs/design/api-and-state-integrity.md §9.4（人类 override）与 §15（删除语义）
-- 对应契约：docs/contracts/state-integrity-schema.sql（「批 4 增量」一节）
--
-- requires-table: flow_stories
--
-- 🔴 运行时由 ensure_schema 落地：本文件是**可审阅的契约与 repair 基线**；生产
--    ``flow.db`` 不跑 MigrationRunner，这两列与两个部分索引由
--    ``src/shepherd/flow/db.py::_ensure_state_integrity_schema()`` 在运行时幂等补齐
--    （同 migrations/020 的口径）。**改本文件必须同步改那里**。
--
-- 两个列，都是 nullable / 带默认值，存量读取路径按列名取值 ⇒ 忽略新列：
--
--   deleted_at_ms            INTEGER  —— 非空 = 已软删（UTC epoch 毫秒，列名守 *_at_ms 纪律）
--   archived_override_reason TEXT     —— 非空 = 这次归档是人类显式覆盖（**永久显示**在 Story 上）
--
-- 🔴 本文件不改变任何行为：
--    软删只在**已开闸项目**上发生（gate_policy.enforce=1），未开闸项目仍走物理删除；
--    覆盖原因只在人类用 /archive <id> <原因> 显式覆盖时写入。
--
-- 幂等性：ALTER TABLE ... ADD COLUMN 由 MigrationRunner 做存在性预检；索引 IF NOT EXISTS。

-- ─────────────────────────────────────────────────────────────
-- 一、删除语义：软删
-- ─────────────────────────────────────────────────────────────

ALTER TABLE flow_stories ADD COLUMN deleted_at_ms INTEGER;

-- 读路径一律 `deleted_at_ms IS NULL`；这条部分索引让「未删的行」分页仍走索引。
CREATE INDEX IF NOT EXISTS idx_fs_alive_page
  ON flow_stories(project_id, updated_at, id) WHERE deleted_at_ms IS NULL;

CREATE INDEX IF NOT EXISTS idx_fs_deleted
  ON flow_stories(deleted_at_ms) WHERE deleted_at_ms IS NOT NULL;

-- ─────────────────────────────────────────────────────────────
-- 二、人类覆盖归档：原因永久留在 Story 上
-- ─────────────────────────────────────────────────────────────

ALTER TABLE flow_stories ADD COLUMN archived_override_reason TEXT NOT NULL DEFAULT '';
