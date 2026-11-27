# Issue 数据模型整改（三步，串行）

> 目标：让数据模型与术语一致 —— **Issue 是容器，project 是它的属性，story 只是 type 值**。
> 约束：每一步独立可回归、可回滚；不一次性改完再跑测试。

## 为什么不一次改完

三步的失败面完全不同：

- 第一步改**语义**（项目归属从绑定表搬到行上），会动授权/可见性路径
- 第二步改**名字**（代码标识符/模块/工具），不动数据
- 第三步改**物理结构**（表名/列名），要写迁移、要在旧库上演练

混在一起，测试红了分不清是语义错了还是名字漏改。串行做，每步全绿再进下一步。

## 第一步：项目列成为唯一真相

**改什么**

- `flow_stories.project_id` 从「触发器维护的投影」改为**唯一真相**
- 建 Issue 时直接写 `project_id`；不再写 `story_project_bindings`
- 读面（列表/详情/鉴权/门禁）只读 `project_id`
- 删除同步触发器 `trg_spb_after_insert` / `trg_spb_after_unbind`
- 旧库回填：`project_id` 为空的行，从有效绑定补齐；再按 `issue_key` 前缀兜底
- 补 `UNIQUE(project_id, issue_number) WHERE project_id != '' AND issue_number > 0`

**语义变化（必须写进文档）**

- 项目归属**创建后不可变**：`bind_story` 同项目幂等，换项目 ⇒ 冲突
- `unbind_story` 仅允许「尚未分配编号」的遗留行；已编号 ⇒ 冲突
  理由：编号前缀含项目 KEY，解绑/换项目会让编号失去意义
- 跨项目移动 = 不支持（Jira 会改 key；我们选择 key 不可变，所以先不做移动）

**不做**：删表。`story_project_bindings` 保留为**只读历史**，第三步再决定归档/删除。

## 第二步：内部组件改名（不动数据）

按依赖从内到外：

1. 领域对象：`FlowStory` → `Issue`、`StoryTrigger` → `IssueTrigger`
2. 模块：`flow/story_owner.py`、`tools/story*.py`、`cron/story_carrier.py` 等
3. 函数/参数：`create_story` → `create_issue`、`get_story` → `get_issue`、`story_id` → `issue_id`
4. 工具名：`story` → `issue`（保留 `story` 别名一个版本）
5. 鉴权动作：`story:read` / `story:write` → `issue:read` / `issue:write`（双读一个版本）
6. 事件 `resource_type='story'` → `'issue'`（读面兼容旧值）
7. JSON 字段 `story_id` 标 deprecated（不立即删）

**不碰**：`plugins/platforms/web/embed.py`（冻结）、历史迁移文件、网关里表示「叙述」的文案。

## 第三步：表/列改名（迁移）

- `flow_stories` → `issues`
- `story_id` → `issue_id`：`flow_phases`、`flow_tasks`、`flow_progress_log`、`story_*`、`avatar_*`、`gate_tokens`
- `story_flow_bindings` → `issue_flow_bindings`
- `story_triggers` → `issue_triggers`
- `story_owner_log` → `issue_owner_log`
- `story_approvals` → `issue_approvals`
- `story_phase_approvals` → `issue_phase_approvals`
- `story_project_bindings` → 归档为 `legacy_story_project_bindings`（确认无读后删除）
- `flow_bugs`：全仓库零写入方，评估后归档/删除

**迁移方式**

- 运行时迁移函数 `_migrate_issue_naming(conn)`：检查 `sqlite_master`，`ALTER TABLE ... RENAME TO` /
  `RENAME COLUMN`，幂等；SQLite 会自动更新外键引用
- 同步补一份 `migrations/` SQL 作为可审阅基线（生产不跑 MigrationRunner，但仓库要有）
- 在旧库副本上演练：行数、外键、索引、触发器、读写全部核对后再合

## 其他要整改的（不在三步主线上，按需插入）

1. **契约 schema 名**：`Story` / `StoryPage` / `StoryDetail` → `Issue*`（第三步后）
2. **API 旧路径** `/v1/stories`：标记 deprecated，下个大版本删
3. **`flow_bugs`**：已退役。新库不再建表；生产表已删除；旧库若仍存在仅由 `gate.open_bug`
   只读兼容。Bug 统一走 `issues.type='bug'`，不接新写入
4. **`domain_events.resource_type`**：`story` → `issue`，旧值保留读兼容
5. **测试 fixture 命名**：`_api_world.add_story` → `add_issue`
6. **文档**：`docs/design/access-and-membership.md`、`glossary.md`、README 索引同步
7. **审计**：迁移前后各跑一次行数/外键/孤儿检查，结果贴进提交说明

## 非目标

- 内部主键改整数（单独排期，需整表重建 + 事件 `resource_id` 映射）
- 按项目分表（已论证不做）
- 类型字母进编号（可变分类不进不可变标识）


---

## 执行记录

- 第一步 `6e943e7`：project_id 唯一真相、停止写绑定、回填 + 唯一索引/触发器
- 第二步 `9b6dcd4` / `11851df` / `e5bc1bc`：领域对象、模块文件、鉴权动作改名（旧名别名保留）
- 第三步 `941854e`：`flow_stories` → `issues` 等 7 张表改名 + 运行时迁移
- 第三步收尾 `85354c6`：16 张表的 `story_id` 列改名 `issue_id` + 运行时迁移；
  网关 `story_session_bindings` 同步改名。演练：生产库副本 N 表 → M 表，
  16 张含旧列的表全部清零，182 条 task 关联正常，外键检查仅剩既有
  `project_members` 孤儿（改动前就存在）。

**兼容层**

- 工具注册名：新增 `issue*` 新名（与 `story*` 同 handler、同策略），旧名保留为兼容别名；
  技能/提示词优先使用新名。
- `domain_events.resource_type`：新写入 `issue`；读侧对 `story` / `issue` 双向展开，
  旧账本与新账本都能被两种过滤读到。
- 仍不动的：`domain_events.action` 的具体动作名、JSON `story_id` 键、模块旧路径别名。

## 生产迁移执行记录（2026-11-27）

- **停服**：`shepherd-listener`、5 个业务网关、`shepherd-web`、`shepherd-notify` 全部停止
  （`shepherd-api` 本来就是 inactive）
- **备份**：`$SHEPHERD_HOME/data/backups/backup.db`
  （N M，`integrity_check=ok`，`flow_stories=<N>`）
- **执行**：`SHEPHERD_HOME=<生产目录> python migrate_prod_issue.py`
  → `ensure_schema()` 自动完成表名 + 列名迁移
- **结果**：N 表 → M 表；`issues=<N>`、`flow_tasks=<N>`、`domain_events=<N>`；
  16 张表的 `story_id` 列清零；`flow_stories` 已不存在；
  `integrity_check=ok`；`foreign_key_check` 仅剩既有的
  `project_members` 孤儿（迁移前同样存在）
- **回归**：`python -m shepherd.api --check` → `ready=true`、`contract_covered=28/28`、
  `missing=[]`；8 个服务重启后全部 `active/running`，近 10 分钟 `journalctl -p err` 零条目
- **保留**：`legacy_story_project_bindings` 表名保留为历史只读；`domain_events.action`
  仍是 `story.*`（调用方按动作订阅，不改）


## `flow_bugs` 处置决定（2026-11-27）

- 生产 `flow_bugs=<N>`，`type='bug'` 的 Issue=0；全仓库无写入方
- 结论：**退役并删除生产表**
  - 新库不再 `CREATE TABLE flow_bugs`
  - `delete_story` 只在表存在时清理，避免旧库/新库分叉
  - 旧库若仍保留该表，`gate._open_bugs` 继续只读兼容，不新增写入
  - 新 Bug 一律是 `issues.type='bug'`，通过 Issue + Phase/Task 走同一条交付验收

## 快捷入口与父工作项（2026-11-27）

- `POST /v1/projects/{projectId}/issues` 新增可选字段：
  - `parent_issue_id`：父工作项内部 id 或 `KEY-123`，必须同项目
  - `phases[]`：每个 Phase 可带 `tasks[]`，在同一事务内随 Issue 一起创建
- 任一 Phase/Task 校验失败 ⇒ 整笔回滚，不留下半个 Issue
- 限额：最多 50 个 Phase，每个 Phase 最多 200 个 Task
- 返回 `phases`（含各自 `tasks`）与扁平 `tasks`；`GET /v1/issues/{id}` 同步返回
  `parent_issue_id`，任务按 `phase.sequence, task.sequence` 排序

### 父工作项补列（2026-11-27 19:03）

- **备份**：`$SHEPHERD_HOME/data/backups/backup.db`
- 停止 8 个服务 → `ensure_schema()` 补 `issues.parent_issue_id` → 重启
- 校验：`parent_issue_id` 列存在、`issues=<N>`、`integrity_check=ok`
- 服务全部 `active/running`；`python -m shepherd.api --check` → `ready=true`、28/28
- 本次只加列，不重写历史行；旧 Issue 的父项为空

### `flow_bugs` 生产删除（2026-11-27 19:22）

- **备份**：`$SHEPHERD_HOME/data/backups/backup.db`
- 生产 `flow_bugs=<N>`、`type='bug'` 的 Issue=0；确认无写入方后删除
- 代码侧：新库不再 `CREATE TABLE flow_bugs`；`delete_story` 仅在表存在时清理；
  `gate._open_bugs` 保留旧库只读兼容
- 校验：表数量 N → M；`flow_bugs` 不存在；`issues=<N>`、`flow_tasks=<N>`；
  `integrity_check=ok`；8 个服务 `active/running`；`api --check ready=true`
