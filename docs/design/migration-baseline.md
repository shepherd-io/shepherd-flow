# 迁移支持基线：flow.db 基线检测与冻结快照

> 面向读者：维护升级与迁移路径的开发者 · 前置阅读：[架构总览](../architecture.md)、[会话与记忆](session-and-memory.md)

升级只对**受支持的旧库**自动改表。本页钉住「旧库从哪一版算起、怎么只读判定、升级起点长什么样」三件事，避免把每个库自己的账本当成产品版本。

## 一、口径

- **产品 schema 号** = `src/shepherd/migrations/` 的最大迁移号，是升级支持窗口的唯一编号。0.3.1 收口时：基线 **043**（0.2.0 线），latest 跟着迁移目录走（050）。
- **不是**各库自己的 `schema_version` 账本。`memory.db` 的账本是**载体基线**（实测 1..15，`migration_runner.py::MEMORY_SCHEMA_MAX = 15`），不能拿 15 与 43 比较；`flow.db` 的生产库**没有账本**，靠 `flow/db.py::ensure_schema()` 幂等自愈。
- 升级支持窗口只对 **flow.db 承载的业务 schema** 落地硬门禁；`runtime.db` / `audit.db` 继续用各自的自愈 DDL，`memory.db` 继续 `MEMORY_SCHEMA_MAX`。

## 二、四态检测（只读）

实现：`src/shepherd/schema_baseline.py`

- `MIN_SUPPORTED_SCHEMA = 43` —— 升级支持窗口的下限。
- `latest_schema_version()` —— 迁移目录的最大迁移号（当前 050）。
- `detect_flow_schema(path=None)` —— 返回 `FlowSchemaDetection(state, reason, missing_markers, detail)`；`path` 省略时取 `paths.py::get_flow_db_path`。

四态（`state` / `reason`）：

- `fresh`：库不存在（`db_missing`）或没有任何业务表（`no_business_tables`）⇒ 允许建库到 latest。**不创建**缺失的文件。
- `supported`：命中 0.3.x 新结构（`agent_branches` 表存在，`agent_branches_present`）或 0.2.0 基线结构标记全部存在（`baseline_markers_present`）⇒ 允许走既有 `ensure_schema()` / 升级迁移。
- `unsupported`：已有 flow 核心表，但 0.2.0 基线标记缺失（`baseline_markers_missing`，`missing_markers` 列出缺口）⇒ 必须先升级到 0.2.0 再升级当前版本。
- `unknown`：库可打开但结构不完整 / 损坏 / 读取失败（`schema_version_undetectable`）⇒ 同样拒绝自动改表，要求人工确认或修复。

0.2.0 基线结构标记（全部存在才算 supported）：

- `projects.display_name`（042）
- `projects.workspace_mode`（041）
- `approval_requests.decided_by_name`（043）

flow 核心表（`issues` / `flow_phases` / `flow_tasks` / `projects` / `approval_requests`）缺表或核心列残缺 ⇒ `unknown`，不按老库误判。`schema_version` 与 `sqlite_%` 内部表不算业务表，也不参与产品版本判定。

**只读约束**：只查 `sqlite_master` 与 `PRAGMA table_info`（连接用 `mode=ro` URI），不建表、不补列、不跑迁移；读取失败不得被吞成「无表的新库」。

## 三、冻结快照（仅测试用）

升级起点的固定输入存放在 `tests/fixtures/flow_schema/`，由**真实 tag 的代码**对新空库执行 `flow/db.py::ensure_schema()` 后导出纯 DDL（不含业务数据与真实 uid）：

- `v0.2.0_043.sql` —— 0.3.1 的升级基线（0.2.0 线）。
- `v0.3.0_049.sql` —— 上一发布快照。

生成命令（可复现，不手写）：

```bash
python3 scripts/dump-flow-schema-snapshot.py v0.2.0 tests/fixtures/flow_schema/v0.2.0_043.sql
python3 scripts/dump-flow-schema-snapshot.py v0.3.0 tests/fixtures/flow_schema/v0.3.0_049.sql
```

脚本用 `git archive <tag> src` 取出该 tag 的源码，以 `PYTHONPATH=<tag>/src` 运行 tag 自己的 `ensure_schema()` 建库，再从 `sqlite_master` 导出 DDL（排除 `sqlite_%`，按 table → index → trigger → view 与名称排序）。

纪律：快照**只新增不改旧**（以后 0.4.x 开始时新增 0.3.1 快照）。

## 四、落地边界

- **本层（B0-a）**：基线常量、只读检测函数、两个冻结快照与测试。不接启动闸门，不改 CI。
- **启动闸门（B0-b）**：只在 flow.db 初始化/迁移入口、**任何 DDL 之前**调用 `detect_flow_schema()`；`unsupported` / `unknown` 立即抛 `schema_unsupported`，不得让 `ensure_schema()` 进入补表/补列。错误信封 details 含 `baseline_version=43`、`detected`、`reason`、`upgrade_hint`，不暴露内部路径或凭据。
- **CI 门禁（B0-c）**：独立卡片接入。

## 五、验证

```bash
python -m pytest tests/test_schema_baseline.py -q
bash scripts/check-docs.sh
```

测试覆盖：四态正反用例、只读性（检测前后 `sqlite_master` 不变、空库不建表、缺失路径不创建文件）、快照可从空库建、真实旧快照判 supported、去掉 043 标记的旧库判 unsupported、仅极少表/损坏库判 unknown、`memory.db` 账本不参与产品版本判定。
