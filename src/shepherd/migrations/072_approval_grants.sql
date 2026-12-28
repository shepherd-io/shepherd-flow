-- 072: 审批作用域 always 授权表 + approval_requests.scope 列（#213 M2 · 纯增量）
-- Approval scope: persisted "always" grants + per-request scope column
--
-- 对应设计：docs/design/approval-scope.md §6.1 / §6.2 / §6.4（0.8.0 · #213）
-- 对应代码：src/shepherd/approval/grants.py（表 DDL + ensure_schema / add_always /
--           lookup / session_* / revoke / list_active / prune）
--           src/shepherd/approval/engine.py（SCHEMA_SQL / _ensure_schema_on /
--           resolve(scope=…) / record_grant_covered / ApprovalRequest.scope）
--           src/shepherd/security/self_guard.py（context.scope + grant 查找 + 审计）
--           src/shepherd/flow/db.py（RUNTIME_REQUIRED_TABLES + _RUNTIME_COLUMN_DDL）
--           src/shepherd/core/loop.py / cron/executor.py（set_session_id 接线）
--
-- requires-table: approval_requests
--
-- 为什么需要：
--   * 审批作用域三值 once / session / always —— 「同一形状的只读请求，批过一次就别再问」。
--   * ``session`` 进程内（不落库）；``always`` 跨会话 30 天、可撤销、**不跨 profile** ⇒
--     需要一个落点：flow.db 新表 ``approval_grants``（``(profile_id, pattern_key)``
--     唯一索引 ⇒ 再次授予 = upsert，行数恒为 1）。
--   * ``approval_requests.scope`` 记「人类对这张卡做了什么作用域选择」；被 grant
--     覆盖的自动行写 ``scope=<grant.scope>``（这样被省掉的卡也能按 scope 统计）。
--
-- 口径：
--   * 表无 CHECK（沿用 023 / 070 纪律：合法值由写侧校验、读侧兜底）；无外键
--     （``profile_id`` 是 profile 目录名，不是 id 表）。
--   * ``scope TEXT NOT NULL DEFAULT 'once'``：纯追加列；老行默认 'once' = 当时语义，
--     **不回填**。
--   * ``approval_grants`` 行只改不删（过期 = ``expires_at`` 过点；撤销 = ``revoked_at``
--     写列；``prune`` 是显式清理）；30 天 TTL 是常量，**不设配置键**。
--   * 键里没有命令正文（``pattern_key = category|verb|form|target|evidence``）。
--   * 本迁移与 ``approval/grants.py::SCHEMA_SQL`` / ``approval/engine.py::SCHEMA_SQL`` +
--     ``_ensure_schema_on`` / ``flow/db.py::_RUNTIME_COLUMN_DDL`` 逐列一致（改一处要改四处）。
--
-- 与 071（#405 decided_by_uid）的关系：071 归 #405；本迁移占 072。
-- 与 runtime.db 的关系：本迁移属于 flow.db 载体（approval_requests / approval_grants
-- 与 flow.db 同库）。生产 flow.db 不跑 MigrationRunner，运行时由
-- ``flow/db.py::ensure_schema()`` 自愈（``_ensure_approval_schema`` 请引擎 / grants 自愈）。
-- 旧库兼容：``ALTER TABLE ADD COLUMN`` 重复执行会 duplicate column ⇒ 由 MigrationRunner
-- 的存在性预检与 flow/db.py 的列检查闸门挡住（幂等）。

CREATE TABLE IF NOT EXISTS approval_grants (
    grant_id           TEXT PRIMARY KEY,
    profile_id         TEXT NOT NULL,
    pattern_key        TEXT NOT NULL,
    pattern_label      TEXT NOT NULL DEFAULT '',
    category           TEXT NOT NULL DEFAULT '',
    verb               TEXT NOT NULL DEFAULT '',
    form               TEXT NOT NULL DEFAULT '',
    target             TEXT NOT NULL DEFAULT '',
    evidence           TEXT NOT NULL DEFAULT '',
    source_approval_id TEXT NOT NULL DEFAULT '',
    granted_by         TEXT NOT NULL DEFAULT '',
    granted_by_name    TEXT NOT NULL DEFAULT '',
    granted_by_uid     TEXT NOT NULL DEFAULT '',
    granted_at         TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    expires_at         TEXT NOT NULL DEFAULT '',
    revoked_at         TEXT NOT NULL DEFAULT '',
    revoked_by         TEXT NOT NULL DEFAULT '',
    revoke_reason      TEXT NOT NULL DEFAULT '',
    use_count          INTEGER NOT NULL DEFAULT 0,
    last_used_at       TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_approval_grants_key
    ON approval_grants(profile_id, pattern_key);

ALTER TABLE approval_requests ADD COLUMN scope TEXT NOT NULL DEFAULT 'once';
