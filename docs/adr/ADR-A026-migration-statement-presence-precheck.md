# ADR-A026: 迁移执行做语句级存在性预检（两本 schema 真源任意顺序共存）

- **ID**：ADR-A026
- **Date**：2026-10-08
- **Status**：accepted
- **Context**：同一张表的 schema 有**两处真源**：版本化迁移文件（新鲜安装与测试的权威，形态是裸 `ALTER TABLE … ADD COLUMN`，非幂等）与幂等自愈声明表（生产库不走迁移、按声明表按需补列，例如 `src/shepherd/cron/storage.py::_ADDED_JOB_COLUMNS`）。两条路径写同一张表时，「自愈先补列、迁移后跑」会让补列撞已存在的列，建库/迁移期直接抛 `duplicate column name`；同源的还有「重命名已完成、迁移再重命名」的 `no such column`。触发与否取决于哪条路径先跑到 —— **顺序敏感**，跑一遍判不出来。
- **Decision**：迁移执行由「整块灌脚本」改为**逐语句执行 + 执行前存在性预检**：`ADD COLUMN` 的列已存在、或 `RENAME COLUMN` 的旧列不在而新列已在 ⇒ 跳过该语句并记一条 WARN；判据只读实际库状态（`sqlite_master` + `PRAGMA table_info`），不用 try/except 吞异常（真错误照旧响亮）；账本语义不变（已应用仍记、未应用仍补）。另加静态守卫：迁移里的补列「列名 + 声明」必须与自愈声明表逐列一致（含负向自证）。
- **Consequences**：任意顺序、任意次数的运行都幂等，顺序不再决定成败；「跳过」这件事在日志里可见。代价：迁移执行从一次 `executescript` 变成逐语句（语句边界用 `sqlite3.complete_statement` 判定）；新增列必须**同时**改迁移文件与自愈声明表，只改一边守卫即红。
- **被否决的备选**：
  1. **让自愈只建表、不补列** —— 会拆掉生产库的自愈路径，未迁移的老库缺列直接报错；
  2. **try/except 吞掉 `duplicate column name`** —— 把真错误（拼错列名/表名）一起吞掉，且跳过不可见；
  3. **靠「跑一遍看看」验收** —— 顺序敏感意味着单次运行不足以判定，必须由用例把两种顺序钉住。
- **Related**：`src/shepherd/migration_runner.py`、`src/shepherd/cron/storage.py`、[调度与定时任务](../design/scheduling.md)、[复盘：迁移账本 × 自愈补列双写撞车](../postmortem/2026-10-08-migration-ledger-vs-selfheal-column-double-write.md)
- **后续（2026-10-12 补正）**：「跳过」的形态**多了一种** —— `ADD COLUMN` 而表在**本库**还不存在 ⇒ 也跳过（补列语义是「保证该列存在」，表由建表者连同列创建；建表迁移没跑过的库上，这条补列还没轮到）。原两条判据（列已在 / 重命名已完成）与 `RENAME COLUMN` 的表不存在照旧抛，**逐字未改**。来由与代价见本文件 2026-10-12 条目。
