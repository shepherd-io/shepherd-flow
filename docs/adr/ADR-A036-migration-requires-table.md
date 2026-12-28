# ADR-A036: 迁移文件可声明 `requires-table` —— 表不在本库就整文件跳过

- **ID**：ADR-A036
- **Date**：2026-11-25
- **Status**：accepted
- **Context**：`flow.db` 的表由 `flow/db.py::ensure_schema()` 幂等自愈（**不走** MigrationRunner），而 `memory.db` 走版本化迁移。新增的 023/024 是**门禁/状态完整性层**，全部 DDL 都挂在 flow 表上（`ALTER TABLE flow_stories`、`CREATE TRIGGER … ON flow_stories`）。若原样放进 `migrations/`，任何「只装迁移账本」的库（测试里的 `memory.db`、部分迁移的旧库）都会在 `no such table` 上炸掉整轮迁移。备选：(a) 让索引/触发器语句也像补列那样逐句跳过缺表 —— **否决**：`tests/test_migration.py::TestMigrationExecution::test_real_errors_still_raise` 明确要求「缺表 = 项目缺迁移，必须响亮」，逐句跳过会把拼错表名一起吞掉；(b) 迁移里顺手 `CREATE TABLE IF NOT EXISTS flow_*` —— **否决**：两个 schema 写手同一张表，必然漂移；(c) 把 flow 表纳入 MigrationRunner —— **否决**：超出本批范围，且会改变 flow.db 的建库权威。
- **Decision**：迁移文件**头注释**可声明 `-- requires-table: a, b`。`MigrationRunner.apply` 执行前检查：库上缺其中任一张 ⇒ **整个文件跳过**（记一条 WARN，`schema_version` 账本照记），一条语句都不执行。整文件而非逐句：一个迁移里的 DDL 互相依赖（加列 → 建索引 → 建触发器），半执行会留下错位结构。**没有声明的文件行为完全不变**（既有 22 个迁移都无声明）。
- **Consequences**：`memory.db` 上 023/024 被跳过（本就不该承载 flow 门禁表），`flow.db` 上完整落地。代价：跳过是**一次性**的 —— 若某库先跑过迁移、后才有 flow 表，需要删掉 `schema_version` 对应行再重跑（WARN 文本里写了这一点）。已知限制：声明表名拼错 ⇒ 该文件永远被跳过（与补列的同名取舍一致）。
- **Related**：[design/api-and-state-integrity.md](../design/api-and-state-integrity.md)、[contracts/release-gate.md](../contracts/release-gate.md)、`src/shepherd/migration_runner.py`、`src/shepherd/migrations/023_state_integrity.sql`
