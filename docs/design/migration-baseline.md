# 迁移支持基线：flow.db 基线检测与冻结快照

> 面向读者：维护升级与迁移路径的开发者 · 前置阅读：[架构总览](../architecture.md)、[会话与记忆](session-and-memory.md)

升级只对**受支持的旧库**自动改表。本页钉住「旧库从哪一版算起、怎么只读判定、升级起点长什么样」三件事，避免把每个库自己的账本当成产品版本。

## 一、口径

- **产品 schema 号** = `src/shepherd/migrations/` 的最大迁移号，是升级支持窗口的唯一编号。0.4.0 收口时：基线 **043**（0.2.0 线），latest 跟着迁移目录走（**056**）。
- **不是**各库自己的 `schema_version` 账本。`memory.db` 的账本是**载体基线**（实测 1..15，`migration_runner.py::MEMORY_SCHEMA_MAX = 15`），不能拿 15 与 43 比较；`flow.db` 的生产库**没有账本**，靠 `flow/db.py::ensure_schema()` 幂等自愈。
- 升级支持窗口只对 **flow.db 承载的业务 schema** 落地硬门禁；`runtime.db` / `audit.db` 继续用各自的自愈 DDL，`memory.db` 继续 `MEMORY_SCHEMA_MAX`。

## 二、四态检测（只读）

实现：`src/shepherd/schema_baseline.py`

- `MIN_SUPPORTED_SCHEMA = 43` —— 升级支持窗口的下限。
- `latest_schema_version()` —— 迁移目录的最大迁移号（当前 067）。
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

**读路径缓存**：检测结果是静态事实（只有迁移 / 换库才变）。`/ready` 与 `api --check` 已有指向同一库的只读连接时传 `conn=`，检测结果按「库路径 + inode + `PRAGMA schema_version` + 迁移账本指纹」进程内缓存（`flow/_schema_cache.py`，见 #353）；不传 `conn`（CLI / 写侧闸门）照旧每次现读。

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

纪律：快照**只新增不改旧**（0.4.0 没有新增起点快照 —— 升级窗口仍由 043 / 049 两条起点验到 latest = 056；将来新增起点快照时只追加、不改旧文件）。

## 四、落地边界

- **本层（B0-a）**：基线常量、只读检测函数、两个冻结快照与测试。
- **启动闸门（B0-b，已落地）**：
  - flow.db 的 DDL 入口在**任何 DDL 之前**调用 `schema_baseline.check_flow_schema_supported()`：`flow/db.py::ensure_schema()` 与 `approval/engine.py::ensure_schema()`（fresh 时委派 `flow/db.py::ensure_schema()` 建到完整 schema，不留半截库）。
  - `unsupported` / `unknown` 立即抛 `SchemaUnsupportedError`（错误码 `schema_unsupported`），不建表、不补列、不建索引；库 schema 逐字不变。`fresh` / `supported` 照常走既有 `ensure_schema()` / 迁移。
  - 测试 / 内部显式 opt-out：`ensure_schema(check_baseline=False)`（构造极简旧表 fixture 测 ALTER 分支时使用）；**没有**生产环境变量绕过开关。
  - 错误信封 details：`baseline_version=43`、`detected`（状态）、`reason`、`upgrade_hint`（unsupported: "先升级到 0.2.0 再升级当前版本"），可选 `missing_markers`；不含库路径、凭据或内部细节。`flow/credentials.py::ensure_schema(conn)` 只是写侧补列兜底（不属初始化/迁移入口），不在闸门范围内。
  - API readiness（`python -m shepherd.api --check` / `/ready`）：`unsupported` / `unknown` ⇒ `ready=false`、`error_code=schema_unsupported`、`details` 同上（另有只含状态/原因/基线号的 `schema_baseline` 摘要）；`python -m shepherd.api` 在监听前自检并以非 0 退出，不静默起服务。
- **CI 门禁（B0-c，已落地）**：
  - **PR 门禁（升级支持窗口）**：`.github/workflows/tests.yml` 的独立 job **`migration-window`**（可见 check 名，不依赖 shard 分配、不藏在注释里）运行 `tests/test_migration_upgrade_window.py`：043 / 049 快照 → 当前 `flow/db.py::ensure_schema()` → latest（056），断言 latest 必需对象齐全、表列 / 索引 / 触发器与全新 latest 库一致、存量行业务行不丢（含 044 重建的 `delivery_manifests` / `acceptance_tasks`）、第二次 `ensure_schema()` 幂等；同时覆盖低于基线的库（去掉 043 标记的 043 快照、0.2.0 之前形态的旧库、残缺库）被 `schema_unsupported` 拒绝且不落任何部分 DDL，以及 043 / 049 不被误判 unsupported。
  - **历史链路审计（001 → latest，非 PR 门禁）**：`scripts/flow-db-migration-audit-001.py` 在空库上按序执行 001 → latest 全部迁移文件（首轮 applied 与迁移目录一致、第二次 `run_all()` 为空、账本完整、关键表存在）；由 `.github/workflows/migration-audit.yml` 在 `schedule`（夜间）与 `workflow_dispatch`（手动）触发。它**不再**是日常 PR 门禁——`< 043` 的 flow.db 本就会被启动闸门拒绝，历史迁移链只需要周期性审计。
  - **真实 tag 复验**：`scripts/flow-db-upgrade-reverify.py --tag v0.2.0 --tag v0.3.0` 用 `git archive <tag> src` 取 tag 自己的代码建空 flow.db，再用当前 `ensure_schema()` 连跑两次并对全新 latest 库做结构对齐；该脚本同样挂在 `migration-audit.yml`（`workflow_dispatch` + 夜间）。实测记录（0.4.0 收口时，latest = 056；`v0.2.0` / `v0.3.0` 两个 tag 现跑）：
    - `v0.2.0`（`b95dd17c7d23`，tag 产品 schema 043）：objects 127 → 170（+43），第二次 `ensure_schema()` 幂等，结构与全新 latest 一致；
    - `v0.3.0`（`eb485257ac9a`，tag 产品 schema 049）：objects 162 → 170（+8），第二次 `ensure_schema()` 幂等，结构与全新 latest 一致。
  - **与 `scripts/flow-db-migration-rehearsal.py` 的分工**：演练脚本面向**某个生产库的只读副本**（backup API 复制 → 副本上连跑两次 `ensure_schema()` → 对账行数 / 摘要 / 幂等 / 源库未写），是上线前的手工演练；本卡的测试与审计脚本用**冻结快照 / 真实 tag** 做可复现回归。两者互不替代，也不改 0.3.0 已验证的「只加不删」迁移原则。
  - **0.3.1 schema 增量**：flow.db 迁移 050（index-only：`idx_ar_source_job`）+ runtime.db 迁移 035（`cron_run_log.run_id` 可空 + 部分唯一索引 `idx_crl_run`）；部署侧的备份 / 迁移 / `schema_unsupported` 处理步骤见 [api-deploy.md §2.6](../api-deploy.md)。
  - **0.4.0 schema 增量（已落地）**：flow.db 迁移 `051_issue_first_owner.sql` —— `issues.first_owner_uid TEXT NOT NULL DEFAULT ''` / `issues.first_owner_at_ms INTEGER NOT NULL DEFAULT 0`（纯追加列，无 CHECK、无索引；First Owner 是单值事实列）。`flow/db.py::_RUNTIME_COLUMN_DDL` 与迁移同构（新鲜库与老库自愈落到同一形状）。
  - **0.4.0 schema 增量（已落地）**：flow.db 迁移 `052_task_key.sql` —— `flow_tasks.task_key TEXT NULL` / `flow_tasks.project_id TEXT NOT NULL DEFAULT ''`（部分唯一索引 `idx_ft_task_key ON flow_tasks(project_id, task_key) WHERE task_key IS NOT NULL`、触发器 `trg_task_key_immutable`）；`project_task_seq(project_id PRIMARY KEY, next_value INTEGER)`；项目设置四列 `projects.task_key_mode TEXT NOT NULL DEFAULT 'auto'` / `projects.task_key_prefix TEXT NOT NULL DEFAULT 'T'` / `projects.task_key_padding INTEGER NOT NULL DEFAULT 3` / `projects.task_required INTEGER NOT NULL DEFAULT 1`（纯追加列、无 CHECK，合法值由 `flow/task_keys.py` 写侧校验、读侧 `*_of` 兜底）。`flow/db.py::_RUNTIME_COLUMN_DDL` / `RUNTIME_REQUIRED_TABLES` / `ensure_task_key_columns` 与迁移同构。
  - **0.4.0 schema 增量（已落地）**：flow.db 迁移 `053_task_lifecycle.sql` —— 只加一列 `projects.auto_resolve_on_last_task INTEGER NOT NULL DEFAULT 1`（默认 **ON**；Task 状态是数据不是 schema，`flow_tasks.status` 无 CHECK，不重建表）。`flow/db.py::_RUNTIME_COLUMN_DDL` 与迁移同构；写侧校验 / 读侧缺列兜底走 `flow/task_lifecycle.py`（`normalize_auto_resolve_on_last_task` / `auto_resolve_on_last_task_of`）。
  - **0.4.0 schema 增量（已落地）**：flow.db 迁移 `054_issue_review_qa_gates.sql` —— `issues` 加 `reviewer_uid` / `qa_uid`（`TEXT NOT NULL DEFAULT ''`）与 `review_policy` / `qa_policy`（`TEXT NOT NULL DEFAULT 'inherit'`），新表 `issue_gate_results`（`gate_key IN ('review','qa')`、`decision IN ('pass','rework','skipped')`、`snapshot_ref`）+ 索引 `idx_igr_lookup(issue_id, gate_key, created_at_ms)` + 两只只追加触发器（拒 UPDATE / DELETE）；状态值 `reviewed` / `accepted` 是 `issues.status` 的数据不是 schema（该列无 CHECK）。`flow/db.py::_RUNTIME_COLUMN_DDL` / `RUNTIME_REQUIRED_TABLES` 与迁移同构；写面见 [工作项状态与角色](work-item-status-and-roles.md) §8.7。
  - **0.4.0 schema 增量（已落地）**：flow.db 迁移 `055_project_gate_switches.sql` —— 只加两列 `projects.review_required` / `projects.qa_required INTEGER NOT NULL DEFAULT 0`（项目级 Review / QA 门禁开关，默认 **OFF**；无 CHECK，合法值由 `flow/issue_gates.py` 写侧校验、读侧 `project_switch_of` / `project_switch_on` 兜底为关）。`flow/db.py::_RUNTIME_COLUMN_DDL` 与迁移同构；写面为 `PATCH /v1/projects/{projectId}`（maintainer / owner）与 `PATCH /v1/issues/{issueId}/gate-policy`（Issue 级 `review_policy` / `qa_policy`，054 已加列）。
  - **0.4.0 schema 增量（已落地）**：flow.db 迁移 `056_issue_business_line.sql` —— 只加两列 `issues.business_line_key TEXT NOT NULL DEFAULT ''` / `issues.business_line_digest TEXT NOT NULL DEFAULT ''`（0.4.0 · 卡 8 / #267：Issue 侧业务线分类单值 + 绑定时刻定义摘要快照；无 CHECK，合法 key 由 `flow/commands.py` 写侧校验 `load_definition`、读侧缺列兜底为空串）。`flow/db.py::_RUNTIME_COLUMN_DDL` 与迁移同构；定义仍跨项目复用（无 project_id / 无层级 / 不追溯）。
  - **0.4.4 schema 增量（已落地）**：flow.db 迁移 `057_task_key_batch_segment.sql` —— 只加一列 `projects.task_key_batch_segment INTEGER NOT NULL DEFAULT 1`（#359：task_key 可选去掉批次段；默认 1 = ON = 旧格式 `T-00-001` 不变；无 CHECK，合法值由 `flow/task_keys.py` 写侧校验、读侧缺列 / 脏值兜底为 true）。`flow/db.py::_RUNTIME_COLUMN_DDL` 与迁移同构；存量 `task_key` 不改不回填。
  - **0.5.0 schema 增量（已落地）**：flow.db 迁移 `058_run_terminal_fields.sql` —— `runs` 表尾加三列 `outcome TEXT NOT NULL DEFAULT 'unknown'` / `result_summary TEXT NOT NULL DEFAULT ''` / `error_code TEXT NOT NULL DEFAULT ''`（#314 / #315 run 终态结果字段：`stop-confirm` 一次写入；无 CHECK，合法值由 `flow/commands.py::confirm_stop` 写侧校验、读侧缺列 / 脏值兜底为 unknown / 空串；不新增索引）。三列同时写在 `CREATE TABLE runs` 表尾（新鲜库与老库列序一致），并登记进 `flow/db.py::_RUNTIME_COLUMN_DDL`（老库自愈同构）。
  - **0.5.0 schema 增量（已落地）**：flow.db 迁移 `059_event_subscriptions.sql` —— 新表 `event_subscriptions`（`id` 主键 = `sub_` + 16 位十六进制、`project_id`、`subscriber_uid`、`event_types` JSON 数组、`filters_json` 默认 `'{}'`、`mode IN ('notify','wake')`、`state IN ('active','paused')`、`epoch` 默认 1、`created_by`、`created_at_ms`、`updated_at_ms`）+ 两个索引 `idx_event_sub_project(project_id, state, mode)` / `idx_event_sub_subscriber(project_id, subscriber_uid)`（#317 4B：内核只存订阅策略，不存投递游标 / 通道目标）。`flow/db.py::ensure_schema()` 的 `CREATE TABLE IF NOT EXISTS` 与本文件逐列一致；不新增 runtime 迁移（runtime latest 仍 035）。
  - **0.5.1 schema 增量（已落地）**：flow.db 迁移 `060_claim_identity.sql` —— 两列：`projects.claim_identity TEXT NOT NULL DEFAULT 'agent'`（项目级 claim 身份策略：`agent` 默认旧行为 / `owner` 代领；#378）与 `task_claims.on_behalf_uid TEXT NOT NULL DEFAULT ''`（owner 代领时的责任 owner 快照；`claim.uid` 仍是智能体凭据 uid）。无 CHECK（写侧 `flow/claim_identity.py` 校验、读侧缺列 / 脏值兜底 `agent` / 空串），不新增索引；`on_behalf_uid` 同时写在 `CREATE TABLE task_claims` 表尾（新鲜库与老库列序一致），两列都登记进 `flow/db.py::_RUNTIME_COLUMN_DDL`。
  - **0.5.2 无 schema 增量（已落地）**：flow latest 仍 **060**、runtime latest 仍 **035**、升级支持基线仍 **043**（0.2.0）；不加 flow 迁移文件、不改 `schema_baseline` 常量。身份账本新增列 `identities.nickname`（#386）由写侧 `identity_store._ensure_schema()` 幂等自愈（含并发 `duplicate column name` 兜底），只读路由不建库 / 不 ALTER、老库缺列读回空串 —— **不占 flow 迁移号**，也不进 `src/shepherd/migrations/`。
  - **0.5.3 schema 增量（已落地）**：flow.db 迁移 `061_phase_revision.sql` —— 一列：`flow_phases.revision INTEGER NOT NULL DEFAULT 1`（#401：Phase 标题可编辑所需的乐观锁版本号，`PATCH /v1/phases/{phaseId}` 的 `If-Match` 判据）。无 CHECK（计数器不是枚举）、无索引、无回填、无触发器；新库与老库列序一致 ⇒ 该列**只在** `flow/db.py::_RUNTIME_COLUMN_DDL` 声明（照 023 `flow_tasks.revision` 先例，不写进 `CREATE TABLE`）。默认 **1**（刻意不同于 `flow_tasks.revision` 的 0）⇒ 存量阶段与新建阶段同值，首次成功编辑后为 2；读面缺列时兜底成 1。runtime latest 仍 **035**、升级支持基线仍 **043**。
  - **0.5.4 无 schema 增量（已落地）**：flow latest 仍 **061**、runtime latest 仍 **035**、升级支持基线仍 **043**（0.2.0）；不加 flow 迁移文件、不改 `schema_baseline` 常量。新增的独立 `reopen` 状态是 `issues.status` 的一个取值 —— 该列无 CHECK（状态是数据不是 schema），不占迁移号；#406 的责任身份判定改的是迁移语义（判定谁可以调），表结构逐字不变。
  - **0.6.0 schema 增量（M1a 已落地，issue #407）**：flow.db 迁移 `062_workflow_foundation.sql`（0.6.0 设计《可编辑的状态、角色与迁移策略》§7）—— 新增 8 张表：`workflow_statuses`（全局状态目录：`key` 主键、`label`、`category`、`semantic`、`builtin`、`deleted_at_ms`、`revision`）、`workflow_roles`（Issue 角色目录：`key` 主键、`label`、`builtin`、`business_line_key`、`deleted_at_ms`、`revision`）、`workflow_role_presets`（`(business_line_key, role_key)` 主键）、`workflow_policies`（`policy_key` 主键、`name`、`initial_status`、`builtin`、`revision`）、`workflow_transitions`（`(policy_key, transition_key)` 主键、`from_status` / `to_status` / `effect` / `allow_any_developer` / `require_reason`）、`workflow_transition_roles`（`(policy_key, transition_key, role_key)` 主键）、`project_workflow_bindings`（`(project_id, issue_type, business_line_key)` 主键，`*` 为通配）、`issue_roles`（`(issue_id, role_key)` 主键、`assignee_uid`、`source`、`assigned_by`、`assigned_at_ms`）+ 索引 `idx_wf_trans_from` / `idx_issue_roles_role` / `idx_pwb_policy`；新增两列 `issues.workflow_policy_key TEXT NOT NULL DEFAULT 'default'` 与 `flow_tasks.role_key TEXT NOT NULL DEFAULT 'handler'`（只在 `flow/db.py::_RUNTIME_COLUMN_DDL` 声明，新鲜库与老库列序一致，升级窗口守住）。seed 内置状态 7（open / in_progress / resolved / reviewed / accepted / reopen / done）、内置角色 5（handler / reviewer / qa / pm / issue_owner）、内置默认只读策略 `default`（`initial_status=open`）与 14 条默认迁移边（`allow_any_developer` 全 0；`confirm_*` 含 `issue_owner` + `pm`；`reopen_accepted` 不配置角色 = 固定 Verifier / 人类 Issue owner 原路径）。存量回填：`issues.workflow_policy_key -> 'default'`、`flow_tasks.role_key -> 'handler'`、`issue_roles` 按 `reviewer_uid -> reviewer` / `qa_uid -> qa` / `owner -> issue_owner` / `assignee -> handler`（空值 / 纯空白不建行，`source='migrated'`）；**不改** `issues.status` 既有值。`flow/db.py::RUNTIME_REQUIRED_TABLES` / `_ensure_state_integrity_schema` DDL / `_ensure_workflow_foundation`（`schema_flags` 一次性 seed + 回填）与迁移同构。本阶段只做数据模型，不动运行时判定（M1b）与配置 API（M1c）；M1a 落地时点 runtime latest 仍 **035**、升级支持基线仍 **043**。**0.6.0 发布口径**：062 是 0.6.0 workflow 里程碑（M1a）的 flow 迁移（M1b 策略引擎 / M1c 配置 API / M2 Task 角色均不加迁移、不改 `schema_baseline` 常量）；**0.6.0 后续另有 063（#408）、064（#269）、065（#326）、066（#419）与 runtime 036（#120）**（见下条），0.6.0 收口时 flow latest **066**、runtime latest **036**、升级支持基线 **043**（0.2.0），与 [releases/v0.6.0.md](../releases/v0.6.0.md) 一致。
  - **0.6.0 schema 增量（#408 已落地）**：flow.db 迁移 `063_claim_lease_expiry.sql` —— 只加一列 `projects.claim_lease_expiry TEXT NOT NULL DEFAULT 'off'`（项目级 claim 租约过期开关：`off` 默认 = `lease_expires_at_ms` 到期**不是**隐式过期依据，claim 只由显式 `release_claim` / `revoke_claims` 释放；`lazy` = 保留 0.6.0 之前的懒清理行为，仅显式 opt-in 的项目启用）。无 CHECK（与 052 / 053 / 060 同纪律：写侧 `flow/claim_lease_expiry.py` 校验、读侧缺列 / 脏值兜底 `off`）、无索引、无回填、无触发器；列只在 `flow/db.py::_RUNTIME_COLUMN_DDL` 声明（新鲜库与老库列序一致，升级窗口守住）。存量行不回填 ⇒ 升级后所有历史项目 `claim_lease_expiry='off'`（**行为变化**，见 [api-and-state-integrity.md](api-and-state-integrity.md) §6.5）。（#408 落地时点）runtime latest 当时仍 **035**；0.6.0 收口时 runtime latest **036**（#120，见下条）、升级支持基线仍 **043**（0.2.0）。
  - **0.6.0 schema 增量（#269 已落地）**：flow.db 迁移 `064_version_release_guard.sql` —— 为 `project_versions` 加四列：`released_by TEXT NOT NULL DEFAULT ''`（通过 release 动作发布的主体）、`release_forced_by TEXT NOT NULL DEFAULT ''`（强制发布操作者）、`release_reason TEXT NOT NULL DEFAULT ''`（强制发布原因）、`release_snapshot_json TEXT NOT NULL DEFAULT ''`（发布时目标 Issue 快照 JSON）。无 CHECK / 索引 / 回填 / 触发器；列只在 `flow/db.py::_RUNTIME_COLUMN_DDL` 声明（新鲜库与老库列序一致，升级窗口守住）；存量行保持空串 = 尚未通过 release 动作发布（不回填、不伪造）。`released_at_ms` 已存在，改为只能由新动作 `POST .../versions/{versionId}/release` 写入。该迁移落地时 flow latest 64（0.6.0 收口 **066**）、runtime latest 当时仍 **035**；0.6.0 收口时 runtime latest **036**、升级支持基线仍 **043**（0.2.0）。
  - **0.6.0 schema 增量（#326 已落地）**：flow.db 迁移 `065_task_key_rekey.sql` —— 新增**瞬时**守卫表 `task_key_rekey_guard`（`task_id` 主键、`actor_uid TEXT NOT NULL DEFAULT ''`、`reason TEXT NOT NULL DEFAULT ''`、`created_at_ms INTEGER NOT NULL DEFAULT 0`；正常恒为空）并**重建**触发器 `trg_task_key_immutable`（`DROP TRIGGER` + `CREATE TRIGGER`，谓词加「该 Task 存在守卫行才放行」）：值 → 别的值 / 值 → NULL 仍一律 abort，只有受审计改号事务（同事务 INSERT 守卫行 → UPDATE `task_key` → 消费守卫行 → 写 `task.task_key_changed` 事件）放行。**两份副本同改**：`flow/db.py::ensure_task_key_rekey_schema`（`RUNTIME_REQUIRED_TABLES` 加 `task_key_rekey_guard`；触发器按现状重建，不能靠 `IF NOT EXISTS`，否则 052 的旧谓词静默留着）。无回填、无数据变更；守卫表残留 = 白名单常开，测试断言成功 / 失败 / 回滚后都为空。该迁移落地时 flow latest 65（0.6.0 收口 **066**）、runtime latest 当时仍 **035**；0.6.0 收口时 runtime latest **036**、升级支持基线仍 **043**（0.2.0）。
  - **0.6.0 schema 增量（#419 已落地）**：flow.db 迁移 `066_project_role_selection.sql` —— 新增两张表：`project_role_selections`（项目选择头行，一项目一行：`project_id` 主键、`selection_mode TEXT NOT NULL DEFAULT 'all' CHECK (selection_mode IN ('all','selected'))`、`updated_by`、`updated_at_ms`、`revision INTEGER NOT NULL DEFAULT 1`；外键 `project_id → projects(id) ON DELETE CASCADE`）与 `project_role_selection_items`（项目启用的全局自定义角色：`(project_id, role_key)` 主键、`selected_by`、`selected_at_ms`；外键 `project_id → project_role_selections(project_id)`、`role_key → workflow_roles(key)`）+ 索引 `idx_prsi_role(role_key)`。**纯加表、无回填、无 seed**（缺头行 = 未启用选择 = 全部自定义角色可用 = 旧行为）；不复制角色词表、不改 `workflow_roles` / `issue_roles` / `ROLE_ORDER`。`flow/db.py::RUNTIME_REQUIRED_TABLES` 加两表名，`_ensure_state_integrity_schema` DDL 与迁移逐字同构；老库缺表读 helper 退化为「未启用选择」。flow latest **65 → 66**；0.6.0 收口时 flow latest **066**、runtime latest **036**、升级支持基线仍 **043**（0.2.0）。
  - **0.7.0 schema 增量（#432 M0 已落地）**：flow.db 迁移 `067_automation_foundation.sql` —— 事件自动化基础层的四张表：`automation_rules`（`id` 主键 `rule_<16 hex>`、`project_id`、`name`、`description`、`enabled`、`rule_revision`、`trigger_json` / `condition_json` / `actions_json`、`start_after_event_id`、`disabled_reason`、`consecutive_failures`、`created_by` / `created_at_ms`、`updated_by` / `updated_at_ms`、`deleted_at_ms`；外键 `project_id → projects(id) ON DELETE CASCADE`）、`automation_runs`（append-only 终态 run log：`id` 主键 `run_<16 hex>`、`project_id`、`rule_id`、`rule_revision`、`rule_name`、`event_id`、`event_action`、`trigger_actor_uid`、`resource_type` / `resource_id` / `issue_id`、`status CHECK IN ('succeeded','failed')`、`actions_json`、`error_code` / `error_message`、`started_at_ms` / `finished_at_ms` / `duration_ms`；唯一 `UNIQUE(rule_id, event_id)`；**不挂外键**，run 历史比规则 / 项目活得久）、`automation_runner_state`（`runner_name` 主键，`last_event_id` / `last_tick_at_ms` / `last_error` / `updated_at_ms`）与 `automation_runner_lease`（`lease_name` 主键，`owner` / `expires_at_ms` / `acquired_at_ms` / `renewed_at_ms`；单活租约名固定 `automation`，`embedded` / `standalone` 共用）+ 索引 `idx_automation_rules_project` / `idx_automation_runs_project`。**纯加表、无 seed、无回填、不 ALTER 任何既有表**（空表 = 没有规则 = 0.7.0 之前的 0.6 行为零变化）；不碰 `workflow_*` / `issues` / `flow_tasks`，不把 `automation` 写进 `workflow_roles`。`flow/db.py::RUNTIME_REQUIRED_TABLES` 加四表名，`_ensure_state_integrity_schema` DDL 与迁移逐字同构（两处同改）。本阶段（M0）只做数据模型 + 事件目录 + 规则校验 / 条件求值纯模块，不含 API / CLI / runner / 动作执行（M1 / M2 / M3）。flow latest **066 → 067**；runtime latest 仍 **036**、升级支持基线仍 **043**（0.2.0）。
  - **0.6.0 runtime schema 增量（#120 已落地）**：runtime.db 迁移 `036_cron_execution_limits.sql` —— `cron_jobs` 加三列 `base_max_runs INTEGER`（存量按 `max_runs` 回填）、`stop_reason TEXT`、`exhaustion_notified_at TEXT`；新表 `cron_grants`（一次续期 = 一行批准记录：`job_id` / `request_id` / `kind` / `approval_action` / `approval_id` / `previous_max_runs` / `added_runs` / `new_max_runs` / `review_days` / `review_at` / `requested_by` / `requested_reason` / `approved_by` / `approved_by_name` / `approved_at` / `status` / `revoked_at` / `revoked_by` / `revoke_reason` / 时间戳，唯一键 `UNIQUE(job_id, request_id)`）+ 索引 `idx_cg_job` / `idx_cg_approval`。载体是 **runtime.db**（不是 flow.db）；`runtime.db` 启动不跑 `MigrationRunner`，运行时自愈副本在 `cron/storage.py::ensure_schema()`（幂等建表 / 补列 / `base_max_runs` 回填），本文件是可审阅契约与 repair 基线（可重放、幂等）。无 CHECK、不回填 `stop_reason`，存量 `max_runs` 不变。flow latest **066**、runtime latest **036**、升级支持基线仍 **043**（0.2.0）。

  - **0.6.1 无 schema 增量（已落地）**：flow latest 仍 **066**、runtime latest 仍 **036**、升级支持基线仍 **043**（0.2.0）；不加 flow 迁移文件、不改 `schema_baseline` 常量。#436 是策略校验 / 终态读侧 fail-closed / `normal_transition` 守卫与 doctor F5 提示；#312 是批量 `task_key` backfill CLI（复用 065 守卫表与 `task.task_key_changed` 审计事件，只处理 `task_key IS NULL` 行），均不占迁移号。
  - **0.7.0 收口**：flow latest **067**、runtime latest **036**、升级支持基线 **043**（0.2.0）；与 [releases/v0.7.0.md](../releases/v0.7.0.md) 一致。067（`067_automation_foundation.sql`，见上条 #432 M0）是 0.7.0 唯一的新迁移 —— 只加 4 张事件自动化表（`automation_rules` / `automation_runs` / `automation_runner_state` / `automation_runner_lease`）+ 2 索引，无 seed、无回填、不 ALTER 既有表。**0.7.0 的 M1–M5 均不占迁移号**：M1（规则配置 API）、M2（runner + CLI + dry-run）、M3（六个 v1 动作 + 引用完整性）、M4（doctor F6 + 运维盘点 + 验收）都不加迁移文件、不改 `schema_baseline` 常量；M5（#434 管理员状态纠错）同样无新表无新迁移 —— 纠错只写 `issues` 行（`status` / `reopen_count` / `revision`，守卫 UPDATE）并追加一条 `issue.status_corrected` 领域事件，`issue_gate_results` 由既有触发器保护、不被改写。4 个 `deployment.automation.*` 配置键（`enabled` / `mode` / `poll_interval` / `batch_size`，默认 `true` / `embedded` / `2.0` / `100`）是配置面增量，不改 schema；无新环境变量、无新 Python 依赖。上文「0.7.0 schema 增量（#432 M0 已落地）」条目的历史事实不改写。

## 五、验证

```bash
python -m pytest tests/test_migration_upgrade_window.py tests/test_schema_baseline.py tests/test_schema_gate.py -q
python3 scripts/flow-db-migration-audit-001.py
python3 scripts/flow-db-upgrade-reverify.py --tag v0.2.0 --tag v0.3.0
bash scripts/check-docs.sh
```

测试覆盖：四态正反用例、只读性（检测前后 `sqlite_master` 不变、空库不建表、缺失路径不创建文件）、快照可从空库建、真实旧快照判 supported、去掉 043 标记的旧库判 unsupported、仅极少表/损坏库判 unknown、`memory.db` 账本不参与产品版本判定；闸门侧覆盖 unsupported/unknown 在 `ensure_schema()` 前拒绝且 sqlite_master 逐字不变、fresh/supported 正常建库升级、审批引擎与凭据写侧同样拒绝、API readiness / `--check` / `/ready` 的 not-ready 与错误码、details 不含路径与密钥；升级窗口侧覆盖 043 / 049 → latest 的必需对象、结构与全新 latest 一致、存量行不丢、二次幂等、低于基线拒绝且无部分 DDL。
