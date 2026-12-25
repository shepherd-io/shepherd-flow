-- 064: 版本发布守卫留痕（#269）
-- Version release guard · project_versions release metadata
--
-- 对应设计：docs/design/version-and-sprint.md（§2.1 实体 / §4.1 接口 / §5 权限）
--           docs/contracts/api-v1.yaml（Version / VersionReleaseInput / release 路径）
-- 对应代码：src/shepherd/flow/commands.py（release_version / update_version）
--           src/shepherd/flow/versions.py（Version 投影）
--           src/shepherd/flow/db.py（建表 + _RUNTIME_COLUMN_DDL 自愈同构）
--           src/shepherd/api/app.py（POST .../versions/{versionId}/release）
--
-- requires-table: project_versions
--
-- 为什么需要：
--   * 版本「已发布」此前只有 ``released_at_ms`` 一个可空时间戳，且只能通过 PATCH 写入 ——
--     没有守卫（目标 Issue 未完成也能标记已发布），也没有记录发布人 / 强制发布原因。
--   * ``POST .../versions/{versionId}/release`` 新增受守卫的发布动作后，需要记录
--     ``released_by``、强制发布时的 ``release_forced_by`` / ``release_reason``，以及
--     发布时目标 Issue 的快照摘要（``release_snapshot_json``）。
--
-- 口径：
--   * 四列都 ``NOT NULL DEFAULT ''``；默认空串 = 尚未通过 release 动作发布。
--   * 存量行不回填（老数据即使已有 ``released_at_ms`` 也保持空串：当时没有记录
--     发布者，不伪造）。
--   * 不加 CHECK / 索引 / 触发器：仅扩展投影与审计留痕，不改状态机。
--   * 版本状态 ``state`` 与发布事实独立：release 动作不改 ``state``。
--
-- 与 runtime.db 的关系：本迁移属于 flow.db 载体（``project_versions`` 是 flow 业务表）。
-- 生产 flow.db 不跑 MigrationRunner，运行时由 flow/db.py::ensure_schema() 自愈：
-- ``_RUNTIME_COLUMN_DDL`` 里登记同名列，老库先 ``PRAGMA table_info`` 再 ``ALTER``；
-- 本文件是同一件事的可审阅契约与 repair 基线 —— 改一处要改两处（逐列一致）。
-- 旧库兼容：ALTER TABLE ADD COLUMN 重复执行会 duplicate column ⇒ 由 MigrationRunner 的
-- 存在性预检与 flow/db.py 的列检查闸门挡住。

ALTER TABLE project_versions ADD COLUMN released_by TEXT NOT NULL DEFAULT '';
ALTER TABLE project_versions ADD COLUMN release_forced_by TEXT NOT NULL DEFAULT '';
ALTER TABLE project_versions ADD COLUMN release_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE project_versions ADD COLUMN release_snapshot_json TEXT NOT NULL DEFAULT '';
