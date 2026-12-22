-- 058: runs 终态字段（0.5.0 · #314 / #315，设计 §4.1）
-- Terminal outcome fields · runs.outcome / runs.result_summary / runs.error_code
--
-- 对应设计：0.5.0 长任务执行设计 §4.1（新增字段 · 迁移 058）/ §4.2（stop-confirm 扩展）
--           docs/design/api-and-state-integrity.md §7.5（Run 的终态结果字段）
--           docs/contracts/api-v1.yaml（Run / stop-confirm 请求与响应）
-- 对应代码：src/shepherd/flow/commands.py（confirm_stop 接收结果字段并写事件）
--           src/shepherd/flow/db.py（_RUNTIME_COLUMN_DDL 自愈同构）
--           src/shepherd/api/app.py（_run_stop_confirm 传参 + _RUN_FIELDS 投影）
--
-- requires-table: runs
--
-- 为什么需要：
--   * ``runs`` 原来只有状态与心跳，没有「这次执行自己成不成功」的落点。协调者
--     想知道上次尝试为什么失败，只能去翻事件流里的事件文本（而事件流不是读面）。
--   * 在 ``runs`` 上补三个可选终态字段，由既有 ``POST /v1/runs/{runId}/stop-confirm``
--     （run 进入终态的唯一写入）一次写入 —— 不新增 finish 路由、不新增 task_runs 表。
--
-- 口径：
--   * ``outcome``：``unknown`` / ``succeeded`` / ``failed`` / ``cancelled``，默认
--     ``unknown``（旧行与旧客户端不写 ⇒ unknown，**不**按 Task 状态猜成功或失败）。
--   * ``result_summary``：可选短摘要，默认空串；长度与密钥模式由命令层校验
--     （2000 字符上限、命中凭据模式即拒），**不进事件 payload**。
--   * ``error_code``：可选稳定错误码，默认空串（命令层限 64 字符）。
--   * 🔴 不带 CHECK（与 052 / 056 / 057 同纪律：ALTER TABLE 只补列、不重跑表级约束）
--     ⇒ 合法值由 ``commands.confirm_stop`` 写入时校验，读侧对缺列 / 脏值兜底。
--   * 存量行不回填：历史 run 一律按 ``outcome='unknown'`` 读出。
--   * 索引：``runs`` 已有 ``(task_id, state)`` 与 ``(claim_id)``，本迁移不加新索引。
--
-- 旧库兼容：ADD COLUMN 重复执行会 duplicate column ⇒ 由 flow/db.py 的「先查列再
--   ALTER」闸门（``_RUNTIME_COLUMN_DDL``）与 MigrationRunner 的存在性预检挡住。
--   🔴 生产 flow.db 不跑 MigrationRunner：运行时由 ``flow/db.py::ensure_schema()`` 自愈
--      （老库的列走 ``_RUNTIME_COLUMN_DDL``；新鲜库由 CREATE TABLE runs 表尾直接带上同三列，
--       列序与 ALTER 追加结果一致）。本文件是同一件事的可审阅契约与 repair 基线
--      —— **改一处要改两处**（两处 DDL 逐列一致）。

ALTER TABLE runs ADD COLUMN outcome TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE runs ADD COLUMN result_summary TEXT NOT NULL DEFAULT '';
ALTER TABLE runs ADD COLUMN error_code TEXT NOT NULL DEFAULT '';
