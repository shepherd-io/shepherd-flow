# ADR-A032: 补列迁移在「表还不存在」时跳过（语句级预检的第三个「无事可做」形态）

- **ID**：ADR-A032
- **Date**：2026-10-12
- **Status**：accepted
- **Context**：迁移执行器的语句级预检（见本文件 2026-10-08 条目）只认两种「无需执行」：`ADD COLUMN` 的列已在、`RENAME COLUMN` 的重命名已完成；**`ADD COLUMN` 而表根本不存在**被算作真错误、照旧抛。但补列迁移的语义是「保证该列存在」，表由建表者**连同列一起**创建 ⇒ 当某条建表迁移没在这个库上跑过时，补列先到就是 `no such table`，整轮迁移中断。真实触发：`tests/test_session_lineage.py` 的「v15 旧库」fixture 用**手写 ignore 名单**排除 016+，新增 022（补列）后名单没同步 ⇒ 这份「旧库」混进了 022、却没有 021 的建表语句 ⇒ 补列撞空表（且只在跑全量时才暴露）。备选：(a) 把 022 补进 fixture 的手写名单 —— 否决：只修这次症状，名单陷阱原封不动；(b) 让 022 自己 `CREATE TABLE IF NOT EXISTS business_lines` —— 否决：建表 DDL 会出现第三处副本，破坏「021 / 022 / `flow/db.py` 三处逐列一致」的既有纪律；(c) 把「表不存在」并入预检的跳过集合（本次采用）。
- **Decision**：
  1. `ALTER TABLE <t> ADD COLUMN …` 而 `<t>` 在**本库**不存在 ⇒ **跳过该语句 + 记一条 WARN**，与「列已在」同一套判据来源（`sqlite_master` + `PRAGMA table_info`）与同一套账本语义（已应用的仍记进 `schema_version`）。
  2. **只加这一种跳过**：`RENAME COLUMN` 的表不存在、「旧列在 / 新列不在」，以及任何非「补列 / 重命名」形态的语句，判据**逐字不变**，照旧抛（真错误必须响亮）。
  3. 测试侧的「旧库」fixture 改为**按文件名里的版本号过滤**（只拷版本 ≤ 15），不再手写名单 —— 将来新增迁移时它自动正确。
- **Consequences**：
  - 得：只加载了部分迁移的库不再被补列 DDL 打断；「v15 旧库」这类 fixture 不会因新增迁移而悄悄失真（`len(applied15) == 15` 与「集合里不含 > 15 的迁移」两条断言同时钉住）。
  - 代价：`ADD COLUMN` 的**表名拼错**也会被当作「还没轮到」而静默跳过（判据只有库的实际状态，无法区分「故意还没建」与「拼错」）。兜底：补列迁移的表名由**建表迁移**的真实存在来体现，且迁移 ↔ 自愈声明表的一致性仍由静态守卫（`tests/test_migration_column_parity_guard.py`）把关。
  - 明确不做：补列迁移代建表（建表 DDL 只应有一处权威）；try/except 吞 `no such table`（跳过会变得不可见）。
- **Related**：`src/shepherd/migration_runner.py`、`tests/test_migration.py`（`TestAddColumnOnMissingTable`）、`tests/test_session_lineage.py`、[架构总览](../architecture.md)、[复盘：迁移账本 × 自愈补列双写撞车](../postmortem/2026-10-08-migration-ledger-vs-selfheal-column-double-write.md)
