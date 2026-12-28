# ADR-A044: 迁移文件声明**载体库** —— 027/028 迁出基线目录，载体错配整文件跳过

- **ID**：ADR-A044
- **Date**：2026-11-26
- **Status**：accepted
- **Context**：`027_session_scope.sql` / `028_binding_chat_type.sql` 讲的 `sessions` /
  `session_bindings` 是**运行时库**（`runtime.db`）的表，文件却躺在 `migrations/`
  （迁移账本库 `memory.db` 的基线，也是测试与新鲜安装的权威）。后果：手工
  `MigrationRunner(flow.db).run_all()` 在 027 的 `CREATE INDEX … ON sessions` 上直接炸
  （表不在本库），而 028 的 `DROP/CREATE TABLE session_bindings` 更糟 —— 不报错，但会在
  flow.db 里**建出**运行时表（错库污染，事后无人察觉）。备选：(a) 给这两条加
  `requires-table: sessions` —— **不够**：`memory.db` 的迁移基线里 001 也建了 `sessions`，
  表级依赖判不出「这是运行时载体」；(b) 让索引/触发器语句逐句跳过缺表 —— **否决**
  （ADR 2026-11-25 已否决，`test_real_errors_still_raise` 钉住「缺表必须响亮」）；
  (c) 按 DDL 自动推断载体表 —— 否决：要猜语句归属，028 的 `CREATE TABLE` 会被判成
  「它自己建载体」，正是要拦的情况。
- **Decision**：
  1. **载体专属迁移住 `src/shepherd/migrations-runtime/`**（默认目录 `migrations/` 是
     账本库基线，`MigrationRunner` 默认只读它）⇒ flow.db / memory.db 的常规运行根本看不到 027/028。
  2. 迁移**文件头**可声明 `-- carrier-db: <name>`。`MigrationRunner.apply` 执行前比对
     「声明载体 vs 目标库载体」：目标库是**另一个已知载体**（`memory` / `runtime` / `flow`，
     取库文件名首段）⇒ **整文件跳过 + WARN**（`schema_version` 照记录，与 `requires-table`
     同一套账本语义）。认不出的库名（测试临时库、手工副本）**不参与判定** ⇒ 放行：
     误杀一条本该应用的迁移比误放代价更大。
  3. 静态守卫 `TestCarrierScope::test_every_runtime_migration_declares_its_carrier`：
     `migrations-runtime/` 里每个文件都必须声明 `carrier-db`，否则新加的运行时迁移会让
     这条纪律静默失效。
- **Consequences**：`MigrationRunner(flow.db).run_all()` 不再报错（默认目录里已没有 027/028），
  拿着 runtime 目录跑到 flow.db 上得到两条 WARN 而不是一次建表。代价：**载体由库文件名
  判定** —— 把 `runtime.db` 复制成 `copy.db` 再跑 runtime 目录不会被拦（视为未声明载体），
  这个盲区写在 `_db_carrier` 的 docstring 里；另一代价是账本一次性：跳过的版本已记入
  `schema_version`，事后要把它们真正应用需删掉对应行再重跑（与 `requires-table` 相同）。
- **Related**：[design/session-and-memory.md](../design/session-and-memory.md)、
  `src/shepherd/migration_runner.py`、`src/shepherd/migrations-runtime/027_session_scope.sql`、
  `src/shepherd/migrations-runtime/028_binding_chat_type.sql`、`tests/test_migration.py`
