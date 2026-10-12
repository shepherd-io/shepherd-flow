# 复盘：迁移账本 × 自愈补列**双写撞车** —— 一次「顺序敏感」的建库失败

> **面向读者**：维护 schema 迁移与生产库自愈路径的贡献者。
> **前置阅读**：[架构总览](../architecture.md)、[调度与定时任务](../design/scheduling.md)、
> [会话与记忆](../design/session-and-memory.md)。
> **影响等级**：中（CI 读数不稳定地红；生产新建库/迁移期可能直接中断）｜ **状态**：已修复。

---

## 一、现象

CI 的 `Tests` 流水线出现一条**收集期之外**的错误（用例级 ERROR，不是断言失败）：

```
ERROR tests/test_kanban.py::TestKanbanTools::test_link
sqlite3.OperationalError: duplicate column name: flow
```

奇怪的是**读法不稳定**：同一份源码，不同会话跑出不同的命中列，甚至跑绿。

- CI：`duplicate column name: flow`（来自迁移文件 019 的补列）
- 某次本机全量：`duplicate column name: running_since`（来自迁移文件 017 的补列）
- 另一次本机独立工作区全量：**0 error**

命中的是**哪一个列**、甚至**是否命中**，取决于运行顺序与库状态 —— 这是本事故的第一
特征：**顺序敏感**，而不是某一条用例稳定失败。

## 二、影响

- **CI 判据不可信**：绿灯不代表没这个问题，红灯也指不到稳定复现的用例；
  排查时「跑一遍看看」的结论会反复翻转，容易得出「偶发/环境问题」的错误结论并搁置。
- **生产建库路径可能中断**：`duplicate column name` 抛在建库/迁移期，意味着一条
  「先自愈、后迁移」的路径会**直接抛错**，而不是补齐 schema。
- **误导排障方向**：错误信息指向迁移文件，但根因是「同一份 schema 有两个写手」。

## 三、根因

`cron_jobs` 这张表的 schema 有**两处真源**，各自都是对的，合在一起就撞车：

1. **版本化迁移文件**（`src/shepherd/migrations/017|018|019_*.sql`）
   —— 「新鲜安装与测试」的权威。形态是**裸** `ALTER TABLE cron_jobs ADD COLUMN …`，
   即**非幂等**（同文件里建表却用了 `CREATE TABLE IF NOT EXISTS`）。
2. **幂等自愈路径**（`src/shepherd/cron/storage.py::ensure_schema()`）
   —— 生产 runtime.db **不走** `MigrationRunner`，靠一张声明表
   `_ADDED_JOB_COLUMNS`（含 017/018/019 的列：`flow` / `story_binding` /
   `story_window` / `steps` …）**按需补列**。这条路径是刻意设计，不是遗留。

两条路径写同一张表，于是：

```
自愈先补列（列已存在）
      ↓
MigrationRunner.run_all() 后跑迁移
      ↓
裸 ALTER TABLE cron_jobs ADD COLUMN flow TEXT   ← 撞「列已存在」
      ↓
sqlite3.OperationalError: duplicate column name: flow
```

还有一条同源的暗雷：018 的 `ALTER TABLE cron_jobs RENAME COLUMN profile TO owner`。
自愈路径已经完成过这次重命名后，再跑迁移会撞 `no such column: profile`。

**为什么「跑一遍」判不出来**：这两条路径是否在同一轮里相遇，取决于该轮先跑到哪个
用例、库此前被谁补过列。⇒ 判据必须是**把顺序钉死的回归用例**，而不是一次运行的结果。

## 四、修复

### 4.1 主修：迁移执行前做**语句级存在性预检**

`MigrationRunner.apply()` 由「整块灌脚本」改为**逐语句执行 + 执行前预检**：

- `ALTER TABLE <t> ADD COLUMN <c> …` —— `<c>` 已在 `<t>` 里 ⇒ **跳过该语句** + 记一条
  WARN 日志；`<t>` 在**本库**还不存在 ⇒ 同样跳过 + WARN（补列语义是「保证该列存在」，
  表由建表者连同列创建；建表迁移没跑过的库上，这条补列还没轮到 —— 见 [ADR](../ADR.md)
  2026-10-12 条目）；
- `ALTER TABLE <t> RENAME COLUMN <旧> TO <新>` —— 旧列不在、新列已在 ⇒ 跳过 + WARN；
- 判据只读**实际库状态**（`sqlite_master` + `PRAGMA table_info`），
  **不靠 try/except 吞异常** —— 真错误（补列/重命名之外的语句撞不存在的表、拼错列名、
  重命名的两个列都不在）照旧响亮抛出；
- 语句边界用 `sqlite3.complete_statement` 判定（注释、字符串字面量、
  `CREATE TRIGGER … BEGIN … END` 体内的分号都不会被误切）。

**账本语义不削弱**：已应用的版本仍记进 `schema_version`，未应用的仍照常补上；
被跳过的只是「已经做过的事」，而且这件事**记进日志**（不静默）。

### 4.2 防漂移静态守卫：两本真源必须逐列一致

同一份 schema 写在两处 = 天然会漂移，所以新增守卫
`tests/test_migration_column_parity_guard.py`：

- 迁移里每个 `ALTER TABLE cron_jobs ADD COLUMN <c> <声明>` 必须在
  `_ADDED_JOB_COLUMNS` 里，且**声明归一化后完全相同**；
- 反向：`_ADDED_JOB_COLUMNS` 里每个列都必须在迁移里有来源（一条 `ADD COLUMN`，
  或一条 `RENAME COLUMN` 的目标 —— `owner` 即后者）。

守卫自带**三组正反对照用例**（植入漂移必红、还原必绿）：改声明、只在自愈里多一列、
只在迁移里多一列。守卫自己空转腐烂时，这些用例会先红。

## 五、防复发

- **顺序被用例钉死**（`tests/test_migration.py::TestCronSchemaSelfHealCollision`）：
  「先自愈 → 后迁移」「先迁移 → 后自愈」「自愈 → 迁移 → 再迁移」三条都必须绿；
  「真错误照旧抛」钉住两条例外（非补列/重命名形态的语句撞不存在的表、重命名的两个列
  都不在）—— 后面那条「补列而表还不存在 ⇒ 跳过」由 `TestAddColumnOnMissingTable`
  单独钉住（2026-10-12 补正，见 [ADR](../ADR.md)）。
- **旧库 fixture 不手写迁移名单**：造「v15 旧库」这类部分迁移库时，按**文件名里的版本号**
  过滤（`tests/test_session_lineage.py`），否则新增迁移会让这份「旧库」悄悄混入未来版本
  —— 本次 `no such table` 的直接触发源就是这个手写名单漏同步。
- **两本真源一致性**：`tests/test_migration_column_parity_guard.py`（含负向自证）。
- **新增列的动作变成两次改动**：迁移文件 + `_ADDED_JOB_COLUMNS`；
  只改一边 ⇒ 守卫红。这是刻意的：让「漏改」在 CI 就暴露，而不是在生产。
- **验收口径**：不接受「跑一遍是绿的」。顺序敏感类缺陷的验收必须包含
  **强制两种顺序**的用例；「子集绿」同样不算数。

### 验证方式

```
# 顺序碰撞回归（两种顺序必须全绿）
.venv/bin/python -m pytest tests/test_migration.py -q

# 两本真源一致性守卫（含正反对照）
.venv/bin/python -m pytest tests/test_migration_column_parity_guard.py -q

# 全量（CI 同款口径）：不再出现 duplicate column name 这一族 error
.venv/bin/python -m pytest tests/ -q
```

## 六、遗留观察（不阻断，记录在案）

- 两条路径产出的**列集合与每列声明完全一致**，但 SQLite 里**物理列序**不同：
  自愈路径存在的是内联建表原文，迁移路径是「建表原文 + ALTER 追加」。
  按列名访问的语义不受影响；若将来有代码依赖 `SELECT *` 的列序，需要显式列名。
- 本事故暴露的是一类结构性问题：**任何「权威写手 + 自愈写手」并存的表**都有同样的
  撞车与漂移风险。新引入自愈路径时，应当同时提供：①语句级幂等（或预检）
  ②两本真源的一致性守卫。
