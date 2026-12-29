# Issue `assigned` 投影与 4xx 拒绝审计（0.8.2 · #540/#541 评估设计）

> **一句话**：#540 给 `issues.status` 新增 `assigned`（有主、未开工）—— 它必须是**受控的持久化投影**
> （一个写手 + 状态目录里的第 8 个内置状态 + 两条策略边 + 一次回填），不是读面算出来的派生值；
> #541 让业务冲突 4xx 落进 `api_audit.db` 的一张**可清理的新表** `api_rejections`，把错误信封里的
> `X-Request-Id` 从「只能靠猜」变成「可以反查」。两项**互相独立**，拆成两张实现卡；#541 是单卡小改动，
> #540 要一个迁移（0.8.2 唯一的 schema 变更）加 8 个触发点。
>
> **面向读者**：修改 `src/shepherd/flow/commands.py`、`flow/status_policy.py`、`flow/lifecycle_actions.py`、
> `flow/completion.py`、`flow/db.py`、`flow/workflow_config.py`、`src/shepherd/api/app.py`、
> `src/shepherd/api/audit.py`、`src/shepherd/api/reads.py` 的贡献者。
>
> **前置阅读**：[工作项状态与角色](work-item-status-and-roles.md)（§三 状态 · §3.0 · §8.9 Task 四态）、
> [生命周期与执行 Flow](lifecycle-and-execution-flow.md)、
> [对外接口与状态完整性](api-and-state-integrity.md)（§4.3 拒绝分级 · §10 拒绝审计 · §12 状态原值透传）、
> [flow-phase-graph](flow-phase-graph.md)（`blocked` 派生态的先例）、[api-deploy.md](../api-deploy.md)、
> [API 接入指南](../api/接入指南.md)。
>
> 状态：**已落地（0.8.2 · #540 卡 A / 卡 B + #541 卡 C）** —— 设计于 0.8.2 拍板并沉淀为本文；flow 迁移 **073**（`assigned` 投影态 + 两条策略边 + 两份回填）、`api_audit.db` 的 `api_rejections` 拒绝账本与其读面 / CLI / 契约（196 → 199 个操作）均已合入（#540 落地记录见 §八）。测试清单见 §五。

---

## 零、结论（TL;DR）

1. **两项拆开实现**（§三）：无代码共享点 —— 一个动 `flow.db` 的状态投影（#540），一个动 `api_audit.db` 的拒绝账本
   （#541）。唯一交集是本文与两条读面契约（新增 1 个 operation 会撞「196 个操作」的断言）。
2. **#540 纳入 0.8.2，拆两张卡**（§六 A / B）：迁移 073（第 8 个内置状态 + 2 条策略边 + 2 条角色行 + 回填）
   与唯一投影写手 + 触发点接线是卡 A；读面 / 字典 / 契约 / 文档是卡 B。
3. **`assigned` 是持久化状态 + 单一写手**（D-540-1，§1.2）：不是读时派生。看板 / 甘特 / sprint 视图读的是
   `issues.status` 原值，`?status=assigned` 走的是 SQL 等值过滤；读时派生要在每个读面重抄一遍，还会让
   「`status` 原值透传」的契约变成一份投影值的拷贝。
4. **投影规则是按触发命令的局部重算，不是「每读一次从 task 重算」**（D-540-2，§1.3）：只对 `open` / `assigned`
   做聚合重算；`in_progress` 的**降级**只允许由「放回待领」类触发（release / revoke / expire / cancel /
   refuse / 撤回 assignee）显式发起 —— 任务 `resolved` 不算「放回待领」，否则最后一个任务收口会把 issue 打回 `open`。
5. **需要迁移 073**（D-540-3，§1.6）：`workflow_statuses` 加 `assigned`（内置 7 → 8）、`workflow_transitions`
   加 `start_assigned`（assigned→in_progress, effect=start）与 `resolve_assigned`（assigned→resolved,
   effect=resolve）、`workflow_transition_roles` 两条 handler 行；**不加 `open → assigned` 边**（那是投影，不是人的迁移）。
   同改 7 处（§1.6 清单），漏一处就有硬编码断言变红。
6. **#539 还漏了 `create_issue`**（D-540-4，§1.4）：建带 `tasks[].assignee` 的 Issue 时，任务行 `INSERT` 没写
   `status` 列（落库默认 `open`）且响应硬编码 `"status": "open"` —— 实测 `flow_tasks.status='open' AND assignee='uid-x'`。
   这是 #539 四态规则的同一条缝，在卡 A 里顺带补（一行列 + 响应字面量）。
7. **#541 纳入 0.8.2，单卡（C）**（§2.10）：
   - **记**：已认证**写**请求的 400 / 403 / 404 / 409 / 412 / 415 / 422（闭集，§2.2）；
     **不记**：401（无主体）、未路由 404 / 405、5xx、读请求 4xx（现有 `read.denied` 只记身份/角色族，不动）。
   - 身份 / 角色族（`audit_details.reason` 非空）**仍然只写** `write.denied`（`domain_events`）——
     新表不写，**无重复**。
   - **新表 `api_rejections`**（同一个 `api_audit.db`，**无** append-only 的 delete 触发器 ⇒ 才能 TTL 清理）；
     不复用 `domain_events`：它有 `trg_de_no_delete`（删不掉）且列形状不同。
   - 保留：默认 14 天（可配 1–90）/ 10 万行上限；读面 `GET /v1/projects/{projectId}/audit/rejections`
     （maintainer+）+ CLI。
   - 性能：现 `record_denial` 实测 **5.95 ms/次**（每次新建连接 + 跑 DDL；200 次 1190 ms）⇒ 新路径要复用连接、
     schema 只初始化一次，目标 ≤ 0.5 ms/次（§2.8）。
8. **只记拒绝，不记成功**（D-541-4）：成功写已在 `domain_events`（命令提交时）+ `idempotency_keys` 留痕；
   逐次成功的量级是拒绝的两个数量级，而诊断问句恰是「为什么被拒」。
9. **不变量**：`_idem_abort` 不动（被拒请求仍可用同一 `Idempotency-Key` 重放）；响应体 / 头逐字不变
   （审计只是旁路写）；审计写失败不得把 4xx 变成 500。
10. **若排期只容一项**：先 C（零迁移、独立、直击 2026-12-29 线上「409 无痕」痛点）；#540 是 schema 变更，
    需要单独 review 窗口（§六 排期建议）。

---

## 一、#540 · issue 层 `assigned` 状态

### 1.1 现状基线（0.8.1，读源码可核对）

**已经为 `assigned` 预埋了的地方**（不是新概念，是半成品）：

- `src/shepherd/api/status_semantics.py` 的 **task** 字典已有 `assigned`（「已分配（有主，尚未开工）」）；
- `src/shepherd/flow/lifecycle_actions.py::current_responsible_from` 把 `assigned` 与 `in_progress` / `reopen`
  同档处理（`assignee` 槽位）—— 十态设计的残留；
- `src/shepherd/tools/issue_archive.py` 的 `UNFINISHED_STATUSES = ("open", "assigned", "in_progress", "reopen")`；
- `src/shepherd/tools/issue_flow.py` 阶段推进的 `("open", "assigned", "reopen")` 集合（走 `start_issue`）；
- `src/shepherd/flow/db.py::update_story_status`（legacy 路径）对 `assigned` / `in_progress` 走
  `require_primary_flow` 启动守卫；
- `docs/design/work-item-status-and-roles.md` §三 的**十态** schema 把 `assigned` 写成默认生命周期的一态
  （`open -> assigned -> in_progress -> resolved -> reviewed -> accepted -> done` + `reopen` / `refused` / `closed`），
  但 §3.0 的 `lifecycle_*` 表族**未落地**；0.6.0（#407 · 迁移 062）落到 `workflow_*` 表的是**七**个内置状态；
- `flow_tasks` 的四态（#539 · commit `94615ae`）：`reassign` / `dispatch` 把 `open + 有主` 落 `assigned`，
  撤回 / `decline` 把 `assigned` 回 `open`。

**缺的**（#540 要补的缝）：

- `workflow_config.BUILTIN_STATUS_KEYS` 七态无 `assigned`；迁移 062 seed 7 状态 / 14 条边；
- `status_policy._BUILTIN_DEFAULT_TRANSITIONS` 没有 `assigned` 的边 ⇒ `start_issue`
  （`EFFECT_START → in_progress`）与 `resolve_issue`（`EFFECT_RESOLVE → resolved`）在 `assigned` 上都是
  `invalid_transition`（`flow/completion.py` 的注释逐字写着「`assigned` 等其它状态没有 resolve 边」）；
- `api/status_semantics.py` 的 **story** 字典缺 `assigned`（`SEMANTICS_VERSION` 要跟着更新）；
- `flow/lifecycle_vocabulary.py` 的回落字典（`workflow_*` 表不存在时用）缺 `assigned`；
- **没有任何写手把 `issues.status` 写成 `assigned`**（`grep "UPDATE issues SET status"` 的 14 个写入口里一个都没有）；
- `create_issue` 建带 assignee 的任务**漏写 task status**（见 §1.4）；
- `append_task` 只在 `PRE_TERMINAL_STATUSES` 上写 issue status（自动重开为 `reopen`），
  不把 `open` Issue 推到 `assigned`；
- `claim` 明确**不改** issue status（`_record_first_owner` 注释：「不改 status（不隐式 open -> in_progress）」）；
- `_maybe_auto_resolve_issue` 硬判 `status_now != 'in_progress'` ⇒ `assigned` 上必跳过（`issue_not_in_progress`）；
- `gateway/run_feishu.py::_unfinished_archive_note` 的枚举 `("open", "in_progress", "reopen")` 缺 `assigned`
  ⇒ 归档 `assigned` 的 Issue 时「未完成」提示会静默消失；
- `valid_status_catalog`（`correct_issue_status` 用）= 内置 7 + 未软删自定义 ⇒ `target=assigned` 今天 400 `invalid_status`。

### 1.2 语义、状态机与写手（D-540-1 / D-540-2 / D-540-3）

**定义**：`assigned` = 「Issue 下有任务已指派给某人，但没有任何任务处于 `in_progress`（被 claim）」。
语义是「有主、未开工」；与 `issues.assignee`（跟进人）**无关** —— `issues.assignee` 是另一个字段，
不驱动状态（与 #540 正文的 Context 一致）。

**优先级**：`in_progress` > `assigned` > `open`。

**它不是手工迁移态**：只能由投影写手写（运维例外：`correct_issue_status` 仍可用，迁移后
`valid_status_catalog` 自动含它）。默认策略新增两条边（只有两条）：

| transition_key | from | to | effect | 角色（`workflow_transition_roles`） |
|---|---|---|---|---|
| `start_assigned` | `assigned` | `in_progress` | `start` | `handler`（与 `start_open` / `start_reopen` 同档） |
| `resolve_assigned` | `assigned` | `resolved` | `resolve` | `handler`（与 `resolve_open` 同档） |

- **不加 `open → assigned` 边**：`open → assigned` 不是用户动作，是投影写入；策略矩阵保持「人做的迁移」语义
  （与 `blocked` 是派生态、不新增第五个任务状态同一个思路，见 [flow-phase-graph](flow-phase-graph.md)）。
- `resolve_assigned` 与既有的 `resolve_open` 对称（`open` 都能直接收口，`assigned` 没有理由不能）；
  它同时兜住「任务在没被 claim 的情况下被直接收口」的场景（维护者 `complete_task` / 自动收口）。
- `_maybe_auto_resolve_issue` 的硬判由 `status_now == in_progress` 放宽为 `status_now in (in_progress, assigned)`
  （有了 `resolve_assigned` 边，`resolve_issue` 在 `assigned` 上就合法了）；其余判据（项目开关、`require_resolution_ready`）
  一字不改。

**唯一写手**：`flow/commands.py::_project_issue_status(conn, *, issue_id, task_id="", allow_downgrade_from_in_progress=False)`，
不另开连接、复用调用方事务（与 `_record_first_owner` 同一个事务纪律）。算法：

```text
row = SELECT id, status, revision FROM issues WHERE id = ?
cur = row.status
if cur not in ("open", "assigned", "in_progress"): return          # 终态 / pre-terminal / reopen / archived 一律不动
agg = SELECT count(*) FILTER status='in_progress',
             count(*) FILTER status='assigned' AND TRIM(assignee) <> ''
      FROM flow_tasks WHERE issue_id = ?
if agg.in_progress:      target = "in_progress"
elif agg.assigned:       target = "assigned"
else:                    target = "open"
if cur == "in_progress" and not allow_downgrade_from_in_progress: return
if target == cur: return
UPDATE issues SET status = ?, revision = revision + 1, updated_at = … WHERE id = ? AND status = ? AND revision = ?
_emit(issue.status_projected, payload={trigger, from_status, to_status, task_id, task_key})
```

- 写库语句自带 `AND status = ?`（乐观条件）+ `revision = revision + 1`（与 `_apply_update` 同口径），
  0 行 = 并发被改 ⇒ 静默返回（投影不是用户请求，不抛 409）。
- `tests/test_flow_reopen_guard.py::ISSUE_STATUS_WRITERS` 必须登记 `("flow/commands.py", "_project_issue_status")`，
  review 理由写进注释：**它是投影写手（不是用户迁移），只写 open↔assigned 与 open/assigned→in_progress，
  不要求主 Flow（`require_primary_flow` 只守 `db.update_story_status` 这条 legacy 路）**。
- 新事件 action：`issue.status_projected`。**不进** `flow/automation_events.py` 的触发器目录（0.8.2 不扩自动化面）；
  订阅者若用 `*.*` 会在 `project_events` 里看到 —— 预期内，写进 release notes。

### 1.3 触发点与规则表（D-540-2）

| 触发命令 | task 变化 | 投影参数 | issue 结果 |
|---|---|---|---|
| `create_issue`（`tasks[].assignee` / issue 级 `assignee` 级联） | 新建任务按有无 assignee 落 `assigned` / `open`（§1.4 修） | 初始 status **直接按聚合算**（不再先 open 再改） | 有 assigned 任务 ⇒ 生来 `assigned` |
| `append_task`（带 assignee） | 新任务 `assigned` | 重算 | `open → assigned`；`reopen` / pre-terminal 走既有 reopen 分支（不动） |
| `reassign(to_uid=…)` | `open + 有主 ⇒ assigned`（#539） | 重算 | `open → assigned` |
| `reassign(to_uid="")` / `decline` | `assigned → open`（#539） | 重算（不降 in_progress） | 无其它 assigned / in_progress ⇒ `assigned → open` |
| `dispatch` | 同 `reassign`（#539） | 重算 | `open → assigned` |
| `claim` | `→ in_progress` | 重算 | `open` / `assigned` → `in_progress`（`reopen` 不动） |
| `release_claim` | `in_progress → open`，清 assignee（若 assignee == claim 持有者） | 重算，`allow_downgrade_from_in_progress=True` | 无 in_progress ⇒ `assigned` 或 `open` |
| `revoke_account` 撤活跃 claim / `_expire_claims` 租约过期 | 同 release | 同上 | 同上 |
| `move_task` | 任务换 Issue（源失去 / 目标获得） | 源 + 目标各重算一次（源侧 `allow_downgrade=True`） | 两侧各自按聚合 |
| `cancel_task` / `refuse_task`（`_stop_task`） | 任务终态 | 重算，`allow_downgrade=True` | 按剩余任务聚合 |
| `record_task_resolved` / `record_verdict` | 任务 `resolved` | 只对 `open` / `assigned` 的 issue 重算；**不降级 `in_progress`** | 保持 `in_progress`（等自动/手动 resolve） |

说明：
- `in_progress` 的降级**只在 `allow_downgrade_from_in_progress=True` 时发生**，且该标志只由「放回待领」类触发传
  —— 这条是防「最后一个任务收口把 issue 打回 open」的栅栏。
- 投影**不做权限判断**（权限已在触发命令里判过）；投影不写 `issue.role_events`、不动 `issue_roles`、不动 Flow 绑定。

### 1.4 与 #539 任务层修正的关系（D-540-4）

- #539（`94615ae`）修的是 **task 层**：`reassign` / `dispatch` / `decline` 通过 `_status_after_assignee()` 把
  「open + 有主 ⇒ assigned」「assigned + 无主 ⇒ open」落地；`in_progress` / 终态原样。**本设计不重做、不改它。**
- **#539 漏网的同一类缝**：`create_issue` 的 `INSERT INTO flow_tasks` 没写 `status` 列（落库默认 `open`），
  返回体也硬编码 `"status": "open"` —— 带 `assignee` 的新任务因此是 `open + assignee` 的不一致行。
  探针实测（World 夹具）：`create_issue(phases=[{tasks:[{assignee:"uid-x"}]}])` ⇒
  `flow_tasks.status='open' AND assignee='uid-x'`。卡 A 顺带修：插入列加 `status`（`"assigned" if assignee else "open"`），
  响应行用同一个值。**这正是 #540 验收第 1 条「born assigned」必须同时满足的两半**（task 与 issue 都要对）。
- issue 层投影**不从** task 层 `assignee` 反推除 §1.3 规则外的任何东西；`issues.assignee`（跟进人）继续由
  `update_issue` / `assign_issue` / `_record_first_owner` 管，与状态解耦。

### 1.5 契约 / 读面 / 过滤 / UI 影响

- **契约** `docs/contracts/api-v1.yaml`：Issue 的 `status` 已是 `{type: string}`（**无 enum**）⇒ 无破坏性变更；
  只需在 `status` 字段与 issue 列表 `status` 查询参数的描述里补 `assigned`，并同步「状态语义字典」那两处文字。
- **过滤**：`GET /v1/projects/{id}/issues?status=assigned` 的 `status_filter` 原样进 SQL 等值条件
  （`api/reads.py`），**无需改代码**；游标 scope 字符串里含 status，天然区分。索引沿用既有 `issues` 上的索引。
- **读面**：`GET /v1/issues/{id}` 的 `status` / `available_actions` 来自策略引擎与投影值，迁移后自动正确；
  `GET /v1/meta/status-semantics` 的 `story` 字典补 `assigned`（`"已分配（有主，尚未开工）"`），`SEMANTICS_VERSION` 更新。
- **workflow 配置 API**（`/v1/workflow/statuses`）：`assigned` 作为第 8 个内置状态出现（`builtin=1`、不可删、可改 label）。
- **UI**：本仓无前端；看板 / 甘特 / sprint 视图是外部工作台，读 `status` 原值即可拿到 `assigned` ——
  release notes 要提醒「状态取值多了一个，客户端的列映射要补一格」。
- **文档**：`docs/design/work-item-status-and-roles.md` §三 的十态（含 `assigned` / `refused` / `closed`）与 0.6.0
  落地后的七内置状态今天**对不上**；卡 B 里把口径对齐（至少注明「当前 builtin 8 态；`refused` / `closed` 未落」）。
  `gateway/run_feishu.py::_unfinished_archive_note` 的枚举补 `assigned`（卡 A 一行）。

### 1.6 迁移与旧数据回填（D-540-3）

新迁移 `src/shepherd/migrations/073_issue_assigned_status.sql`（当前最大 072、共 66 个 `.sql`）：

```sql
-- 1) 第 8 个内置状态
INSERT OR IGNORE INTO workflow_statuses (key, label, category, semantic, builtin, revision)
  VALUES ('assigned', 'Assigned', 'todo', 'assigned', 1, 1);
-- 2) 两条边（assigned 的 start / resolve）与两条 handler 角色行
INSERT OR IGNORE INTO workflow_transitions
  (policy_key, transition_key, from_status, to_status, effect, allow_any_developer, require_reason)
  VALUES ('default', 'start_assigned',   'assigned', 'in_progress', 'start',   0, 0),
         ('default', 'resolve_assigned', 'assigned', 'resolved',    'resolve', 0, 0);
INSERT OR IGNORE INTO workflow_transition_roles (policy_key, transition_key, role_key)
  VALUES ('default', 'start_assigned', 'handler'),
         ('default', 'resolve_assigned', 'handler');
-- 3) 回填 · 修 #539 漏网（create_issue 产生的 open + assignee 任务）
UPDATE flow_tasks SET status = 'assigned'
 WHERE status = 'open' AND TRIM(COALESCE(assignee, '')) <> '';
-- 4) 回填 · 只做 open -> assigned（不做 open -> in_progress：那是执行态，迁移不猜）
UPDATE issues SET status = 'assigned', revision = revision + 1,
       updated_at = datetime('now', 'localtime')
 WHERE status = 'open'
   AND id IN (SELECT DISTINCT issue_id FROM flow_tasks WHERE status = 'assigned');
```

- 幂等：`INSERT OR IGNORE` + `UPDATE … WHERE status = 'open'`（重跑零变化）。
- 迁移文件按 062 的惯例声明依赖表（`workflow_statuses` / `workflow_transitions` /
  `workflow_transition_roles` / `issues` / `flow_tasks`）；老库缺表 ⇒ 走既有「整文件跳过」机制，
  运行期由 `db.py::ensure_schema()` 的幂等 seed 落地（`_WORKFLOW_FOUNDATION_SEED_SQL`）。
- 回填不发事件（迁移不是一次动作、没有 actor）；只 bump `revision`，让持 `If-Match` 的客户端看到变化。
- **回滚**：旧代码在 `assigned` 上会 `invalid_transition` ⇒ 升级说明写一条回滚 SQL
  （`UPDATE issues SET status='open', revision=revision+1 WHERE status='assigned'`）+ 撤 073 的三类 seed 行。

**「改一处要改 N 处」清单（漏一条就有硬编码断言变红）**：

1. `src/shepherd/migrations/073_issue_assigned_status.sql`（新）；
2. `flow/db.py::_WORKFLOW_FOUNDATION_SEED_SQL`（运行时 seed 的**有意副本**，与 062 逐行同构，须同改）；
3. `flow/workflow_config.py::BUILTIN_STATUS_KEYS`（7 → 8；注释也写着「7 个」）与 `flow/status_policy.py::_BUILTIN_DEFAULT_TRANSITIONS`
   （14 → 16 条；与 062 seed 逐行同源）；
4. `api/status_semantics.py`（story 字典 + `SEMANTICS_VERSION`）；
5. `flow/lifecycle_vocabulary.py`（回落字典 + 动作）；
6. `tests/test_workflow_foundation.py`：`len(statuses) == 7`（两处：fresh 与 legacy 自愈）、`BUILTIN_STATUSES` 集合、
   迁移边集合 / 条数；`tests/test_migration.py` 的迁移数量 / 版本表（按 `expected_versions(migrations_dir)` 派生，
   若仍有硬编码计数一并改）；`tests/test_flow_reopen_guard.py` 的 `ISSUE_STATUS_WRITERS` 登记；
7. `docs/contracts/api-v1.yaml` 描述 + `docs/design/work-item-status-and-roles.md` 状态口径 + release notes 草案。

### 1.7 工作量与 0.8.2 可行性

- **工作量**（估）：卡 A ≈ 1.5 人日（迁移 073 + seed/常量/策略边/字典 + 投影写手 + 8 个触发点 + `create_issue` 修复
  + 守卫登记 + 单测）；卡 B ≈ 0.5 人日（读面 / 字典 / 契约 / 文档 / 迁移回填验证）。
- **可行性**：0.8.2 可做，但它是本版**唯一的 schema 迁移**（0.8.2 其余设计卡多为零迁移）⇒ 需要独立 review 与
  一次生产库副本的回填演练（按 [migration-baseline](migration-baseline.md) 的流程）。
- **风险**：见 §四。

### 1.8 验收（#540）

- 建 Issue（一个任务带 assignee，未 claim）⇒ `issues.status = 'assigned'` 且 `flow_tasks.status = 'assigned'`；
- `reassign` 一个 `open` 任务 ⇒ issue `assigned`；`dispatch` 同；
- `claim` 该任务 ⇒ issue `in_progress`；`release_claim` / 撤回最后一个 claim ⇒ issue 回 `open`（仍有别的 assigned ⇒ `assigned`）；
- `reassign to_uid=""` / `decline` ⇒ 任务 `assigned → open`，issue 回 `open`；
- `GET /v1/projects/{id}/issues?status=assigned` 返回这些 Issue；
- `correct_issue_status(target_status='assigned')` 合法（`valid_status_catalog` 含它）；
- 旧库：`open` + 有 assigned 任务的 Issue 在 073 后变 `assigned`（且 `open + assignee` 任务被修复），重跑零变化；
- 终态 / `resolved` / pre-terminal / `reopen` 的 Issue 不被任何投影触发改动（负向断言）。

---

## 二、#541 · 业务冲突 4xx 的拒绝审计

### 2.1 现状基线（0.8.1，读源码可核对）

1. `ApiApp.handle()`（`api/app.py`）把 `errors.ApiError` 交给 `_error_response(exc, request_id)` —— 返回信封
   （`request_id` 在体里）+ `X-Request-Id` 头；**什么都不写**。`request_id` 来自 `_request_id(headers)`
   （接受客户端 `X-Request-Id` ≤ 128 字符，合规字符集；否则 `uuid4().hex`）。
2. `_record_write_denial()` 是写侧唯一的拒绝记账点，但它第一行就 `reason = error.audit_details.get("reason")`，
   **空的直接 `return`**（docstring 逐字：「没有 `audit_details.reason` ⇒ 不记」）。调用点只有 `_command_result()`
   与 `_write_operation` 里 approval 相关的两处 —— 只覆盖身份 / 角色族（404 `project_hidden` / `story_hidden`、
   403 `forbidden_role`）。
3. 读侧 `read.denied` 同样只记身份 / 角色族（`_authenticate_project` / `_ensure_project_visible` / `_deny_story`）。
4. `api/audit.py` 落在 `$SHEPHERD_HOME/api_audit.db` 的 `domain_events` 表（与 flow.db 同形），带两条触发器
   `trg_de_no_update` / `trg_de_no_delete`（**append-only，删不掉**）。
5. `record_denial()` 每次调用 `_connect()`：新建 sqlite 连接 + 跑 4 条 `SCHEMA_SQL` DDL + `PRAGMA WAL` + `chmod 600`，
   然后 `events.append` + `commit` + `close` —— **实测 5.95 ms/次**（200 次 1190.4 ms，本机）。
6. `_idem_abort()` 在命令失败时删 `idempotency_keys` 占位（失败请求不留幂等行 ⇒ 可重放）。
7. `domain_events` 只在命令**成功提交**时写。
8. `ApiRequestHandler.log_message()` 在 `api/server.py` 里默认静默（只有构造 `ApiServer(log_sink=…)` 才有 output）；
   默认无 HTTP access log。
9. `api_audit.db` **无读面**：没有读它的 API 路由（`/v1/agent-branches/{id}/audit` 是另一个子系统 `branch_audit.py`），
   也没有 CLI。

### 2.2 记什么 / 不记什么（D-541-1）

**记**：已认证的**写**请求，在进入路由之后被拒的 4xx（`errors.ApiError.http_status ∈ {400, 403, 404, 409, 412, 415, 422}`），
且**不带** `audit_details.reason`（身份 / 角色族由既有 `write.denied` 记）。覆盖 issue 点名的那一族：
`already_claimed`、`version_conflict`、`takeover_unconfirmed`、`dependency_unmet`、`idempotency_mismatch`、
`invalid_argument`、`not_task_responsible`、`not_task_assignee`、`issue_terminal`、`pending_human_approval` ……
以及资源不存在类的写 404（`task_not_found` / `issue_not_found`：调用方打错 id 也要查得到）。

| 响应族 | 记？ | 落点 |
|---|---|---|
| 401 `unauthorized` / `token_expired` / `account_disabled` | ❌ | 无审计主体（actor 为空）；暴力探测噪声 |
| 未路由的 404 / 405（`_unrouted`） | ❌ | 没有 operation、没有主体 |
| 400 `invalid_argument`（auth 之后：body 非 JSON / 未知字段 / 缺必填） | ✅ | `api_rejections` |
| 403/404 身份 / 角色族（带 `audit_details.reason`） | ✅ **既有** | `write.denied`（**不**写新表） |
| 403 其它（`not_task_responsible` / `self_approval` / …） | ✅ | `api_rejections` |
| 404 写资源不存在（`task_not_found` / `issue_not_found`） | ✅ | `api_rejections` |
| 409 业务冲突（`already_claimed` / `version_conflict` / `dependency_unmet` / `idempotency_mismatch` …） | ✅ | `api_rejections` |
| 412 / 415 / 422（`If-Match`、`Content-Type`、不可处理） | ✅ | `api_rejections` |
| 5xx（`internal_error` / `schema_unsupported` 503） | ❌（0.8.2 不做） | 见 §2.10 后续池 |
| 读请求的 4xx（`invalid_cursor` 等） | ❌（0.8.2 不做） | 同上 |

### 2.3 存储：新表 `api_rejections`（D-541-2）

在同一个 `api_audit.db`（`SHEPHERD_API_AUDIT_DB`），与 `domain_events` 并存：

```sql
CREATE TABLE IF NOT EXISTS api_rejections (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  occurred_at_ms  INTEGER NOT NULL,
  request_id      TEXT NOT NULL DEFAULT '',
  method          TEXT NOT NULL DEFAULT '',
  endpoint        TEXT NOT NULL DEFAULT '',   -- 路由模板（WriteRequest.route 去掉方法前缀）
  operation       TEXT NOT NULL DEFAULT '',   -- 路由 key（spec.key / request.operation）
  actor_uid       TEXT NOT NULL DEFAULT '',
  actor_agent     TEXT NOT NULL DEFAULT '',
  project_id      TEXT NOT NULL DEFAULT '',
  resource_type   TEXT NOT NULL DEFAULT '',
  resource_id     TEXT NOT NULL DEFAULT '',
  response_status INTEGER NOT NULL DEFAULT 0,
  code            TEXT NOT NULL DEFAULT '',
  level           TEXT NOT NULL DEFAULT '',
  details_json    TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_rej_project_time ON api_rejections(project_id, occurred_at_ms, id);
CREATE INDEX IF NOT EXISTS idx_rej_request      ON api_rejections(request_id);
CREATE INDEX IF NOT EXISTS idx_rej_code         ON api_rejections(project_id, code, occurred_at_ms);
CREATE INDEX IF NOT EXISTS idx_rej_actor        ON api_rejections(project_id, actor_uid, occurred_at_ms);
```

- **为什么不是复用 `domain_events`**：它的 `trg_de_no_delete` 让 TTL 清理无法实现；它的列（`action` / `payload_json`）
  装不下按 `code` / `actor_uid` / `project_id` / `occurred_at_ms` 的过滤索引；而且 `write.denied` / `read.denied`
  的既有行与读法都不该被牵连。
- `endpoint` 用**路由模板**（`WriteRequest.route` 形如 `POST /v1/tasks/{taskId}/claims`，取后半段），不带真实 id；
  `resource_id` 才放具体 id —— 这样按 endpoint 聚合才不会被 id 打散（既有 `write.denied` 记的是 `request.path`，
  两者口径不同，文档写明，不回改旧行）。
- **保留**：`SHEPHERD_API_AUDIT_REJECTION_TTL_DAYS`（默认 **14**，夹在 1–90），行上限 **100_000**。
  清理：写入路径每 200 次顺带 prune 一次（摊销）+ CLI 显式 prune；按 `occurred_at_ms < now - ttl` 删，
  再按 `id` 从旧到新删到 `≤ 上限`。读端点默认 `since = now - 7d`。
- 表建在 `api/audit.py` 的 `SCHEMA_SQL`（同一处 DDL，追加两条 CREATE，**不动** `domain_events` 的 DDL 与触发器）。

### 2.4 写入点与 `request_id` 关联（D-541-3）

- **唯一 choke point**：`ApiApp._write_operation()`（`api/app.py`）。鉴权（`_authenticate`）**之后**把
  「`build_write_request` + handler 分派」整段包进 `try / except errors.ApiError`：
  记一条 → 重新 raise（响应与头逐字不变）。
  - 这样鉴权失败（401）天然不记；422/415/400 的**传输解析失败**（`build_write_request` 里抛的）也能记到
    （此时 `request` 对象还没建出来 ⇒ actor 取自 `who`、endpoint 取 `spec.route`、resource 取路由参数）。
  - 需要把 `_dispatch` 里 `_match(...)` 已经算好的 `params` 传进 `_write_operation`（今天是丢掉参数的），
    让失败时也能取 `params["projectId"]` / `params["taskId"]` 算 `project_id` 与 `resource_id`。
- **跳过规则**：`if exc.audit_details.get("reason"): return` —— 身份 / 角色族已经由 `_write_operation` 两处 /
  `_command_result` 记了 `write.denied`，新路径不写 ⇒ **无重复**。
- **字段来源**：`actor_uid = _audit_actor_uid(who)`（与 `_record_write_denial` 同法）；`actor_agent` 取 who 的
  agent 标签（同 `audit_actor` 口径）；`project_id` 取路由参数 `projectId`，或从 `request.path_params`
  按既有 `_write_resource()` 映射补齐（该函数今天对 `project_*` 路由返回空 ⇒ 同时补上 `projectId` 这一格）；
  `resource_type / resource_id` 复用 `_write_resource()`；`details_json` 走白名单（§2.6）。
- **永不抛**：`insert_rejection()` 自己吞异常 + `logger.warning`（与 `record_denial` 同一纪律：审计失败不得把
  409 变成 500）。
- **与幂等的关系**：不改 `_idem_abort`；被拒请求重放同一 `Idempotency-Key` 照旧走（记录只是旁路）。
  每次重放会各记一行（同一 `request_id` 不同 ⇒ 可数次数）。

### 2.5 只记拒绝、不记成功（D-541-4）

成功写已在 `domain_events`（命令提交时）与 `idempotency_keys` 留痕；逐次成功的量级远大于拒绝（每写一行要多一条
索引 + commit），而运维真正问的问题是「**这个 `request_id` 为什么被拒了**」。成功面的可观测性走既有事件流
（`GET /v1/projects/{id}/events`）+ 未来的 access log，不进本表。

### 2.6 读面与权限（D-541-5）

- 新增 1 个操作：`GET /v1/projects/{projectId}/audit/rejections`
  - **权限**：项目 **maintainer / owner**（新增只读动作 `audit:read` 进角色矩阵；developer / reporter 不足）；
    非成员 ⇒ 404 `project_hidden`（不泄露存在性，与读侧同口径）；成员但角色不足 ⇒ 403 `forbidden_role`；
    两者都按既有读侧口径落 `read.denied`。
  - **参数**（全部白名单 `_reject_unknown`，未知 ⇒ 400 `invalid_argument`）：
    `since`（epoch ms，缺省 `now - 7d`）、`until`、`code`（精确）、`actor_uid`、`resource_type`、`resource_id`、
    `request_id`、`cursor`、`limit`（缺省 50、上限 200，`pagination.clamp_limit`）。
  - **排序 / 游标**：`occurred_at_ms DESC, id DESC`，keyset 游标 `pagination.encode_cursor({"t": …, "i": …})`（HMAC 签名）。
  - **返回**：`{ "items": [ {…列 + details 对象…} ], "next_cursor": str | null }`。
  - **连接**：`api_audit.db` 以只读方式打开（`mode=ro`）；**不碰 flow.db**（权限判定那一次读除外，走既有读连接）。
  - `since > until` ⇒ 400 `invalid_argument`；`limit` 越界按既有 clamp（不报错）。
- **CLI**：在既有 CLI 命名空间下加只读 `rejections` 列表（`--project` / `--since` / `--code` / `--request-id` / `--limit`）
  与 `rejections prune`（`--days` / `--max-rows`）；具体子命令挂点由实现卡按 `shepherd api …` / `shepherd audit …` 现状选。
- **契约同步**：`docs/contracts/api-v1.yaml` 加 1 个 operation（196 → 197）⇒ 同卡改
  `tests/test_api_identity_directory.py`（`len(contract_operations()) == 196` → 197）与
  `docs/README.md` 里「196 个操作」的文案；`docs/api-deploy.md` 与 [API 接入指南](../api/接入指南.md) 补「4xx 留痕 + 用
  `request_id` 反查」的一节。
- `write.denied` / `read.denied` 的既有读法不变（它们仍在 `domain_events`，本版不加读面；需要合并查看时用
  sqlite 手查，文档写明）。

### 2.7 隐私与体积（D-541-6）

- **不存**：请求体、`Authorization`、任何凭据 / token、响应体。
- `details_json` 只收**标量白名单**：`reason`、`field`、`expected_revision`、`current_revision`、`current_fence`、
  `task_id`、`issue_id`、`allowed`、`hint`；序列化后 > 1024 字符 ⇒ 截断并加 `"truncated": true`。
- `actor_uid` / `actor_agent` / `project_id` / `resource_id` 与既有 `domain_events` 同口径（`api_audit.db` 已是 0600）。
- `endpoint` 是模板，不含真实 id（§2.3）。

### 2.8 性能与写放大（D-541-7）

- 实测：`record_denial` 200 次 = 1190.4 ms ⇒ **5.95 ms/次**；其中 sqlite 开关连接 ~0.05 ms，
  `events.append`（复用连接）~0.018 ms / 次 —— 开销几乎全在「每次新建连接 + 跑 4 条 DDL + WAL pragma」。
- 设计：`api/audit.py` 提供 `insert_rejection()`：进程内按 resolved path 缓存**一个**连接（`check_same_thread=False` +
  锁），schema 只初始化一次（per-path flag），WAL + `synchronous=NORMAL`，每次 1 条 INSERT + commit。
  目标 ≤ 0.5 ms/次；失败回落为「新建连接写一次」（同今天）且仍不抛。
- 写放大：只在**被拒**路径写。最坏情形是 409 重试风暴（如 100 rps）⇒ 100 行/s ⇒ 14 天 1.2 亿行远超上限
  ⇒ 行上限 100k 生效、水轮按 id 删最旧；文档写明「风暴下保留窗口自然缩短」，并在读面响应里给出 `retention` 信息（可选）。
- 预算：拒绝路径多 ≤0.5 ms 的同步写；不新增线程、不排队、不异步（简单、可预测、失败不丢）。

### 2.9 不改的语义

- `_idem_abort` 与幂等占位删除逻辑**不动**（被拒请求可重放）。
- 响应体 / 响应头 / `X-Request-Id` 逐字不变；审计写失败只留 WARNING。
- `write.denied` / `read.denied` 的行数与含义不变（`test_api_write_denial_audit.py` 里只改一条：
  `test_business_conflict_is_not_audited`（第 288 行）⇒ **契约变更**：现在业务冲突会进 `api_rejections`，
  用例改为断言「`domain_events` 里零行、`api_rejections` 里一行」，docstring 写明契约变更）。

### 2.10 纳入建议

- **纳入 0.8.2**：单卡 C（估 ≈ 1 人日）：`api/audit.py` 新表 + `insert_rejection` + prune、`api/app.py` 单点与跳过规则、
  读端点 + 契约 + 操作数断言、CLI、测试（§五）、文档。
- **后续池（不进 0.8.2）**：5xx 记录；读侧 4xx 记录（`invalid_cursor` 等）；HTTP access log（`log_sink` 默认开）；
  `domain_events` 与 `api_rejections` 的联合读面；把 request_id 送进结构化日志。

---

## 三、两项关系、共享点与排期

- **无代码共享点**：#540 写 `flow.db` 的 `issues.status`（命令层事务内）；#541 写 `api_audit.db` 的新表（API 层旁路）。
  唯一交集：两者都改读面契约的描述；#541 新增 operation 会把契约操作数从 196 抬到 197 ⇒ 与 #540 的文档行
  在同两个文件里相邻（`docs/README.md`、`docs/contracts/api-v1.yaml`）——**合入顺序**上要么串行，要么约定
  「操作数断言只由 C 改」，避免两卡同时改同一行。
- **依赖**：无。C 可先合（零迁移）；A 需要迁移 review 窗口；B 跟 A 同批。
- **排期建议**：C → A → B（若本版排期紧，C 单独交付已能解掉线上「409 无痕」的痛点）。

---

## 四、风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 迁移 073 在 `assigned` 上回滚旧代码 | 旧代码 `start_issue` / `resolve_issue` 在 `assigned` 上 `invalid_transition` | 升级说明给回滚 SQL（回填 `open` + 撤 seed 行）；迁移只做 `open → assigned` + 修复任务行 |
| 硬编码「7 个内置状态 / 14 条边」的断言散落 | 漏一处分支就是红的 | §1.6 清单 + `grep "len(statuses) == 7"` / `BUILTIN_STATUS_KEYS` / `_BUILTIN_DEFAULT_TRANSITIONS` 全扫 |
| 投影写手绕过策略引擎与主 Flow 守卫 | 看起来像「又一条能改状态的野路子」 | 写进 `ISSUE_STATUS_WRITERS` 登记并在注释里写明「投影不是用户迁移」；不改 `db.update_story_status` 的 `require_primary_flow` |
| `in_progress` 被误降级（任务收口把 issue 打回 open） | 流程状态回退、门禁语义乱 | `allow_downgrade_from_in_progress` 只由「放回待领」类触发传；负向用例锁死 |
| 新事件 `issue.status_projected` 进 `project_events` / `*.*` 订阅 | 通知桥 / 订阅方多收一类事件 | 不进 automation 触发器目录；release notes 注明 |
| `run_feishu` 归档提示 / `correct_issue_status` 目录缺口 | 归档 `assigned` 无提示、纠错到 `assigned` 400 | 卡 A 补枚举；迁移后目录自动含它 |
| 审计写 6 ms 拖慢拒绝响应（风暴时更明显） | 409 重试链变慢 | 缓存连接 + schema 只初始化一次；目标 ≤0.5 ms；失败降级 |
| 新表无限增长 | `api_audit.db` 膨胀 | TTL 14 天 + 100k 行上限 + 写路径摊销 prune |
| 读端点权限过宽（泄露他人被拒记录） | 跨项目/低角色可见 | maintainer+ 档 + 非成员 404 与 `read.denied`；`audit:read` 进矩阵 |
| 审计失败把 4xx 变成 500 | 可用性 | `insert_rejection` 永不抛，只 WARNING |
| 两卡在同一文档行打架 | merge 冲突 / 断言互踩 | 操作数断言只由 C 改；或串行合入 |

---

## 五、测试清单

### 5.1 #540（卡 A / B）

`tests/test_flow_commands.py`
1. `create_issue` + `tasks[].assignee` ⇒ `issues.status='assigned'` **且** `flow_tasks.status='assigned'`（两半都断言，"born assigned"）；
2. `create_issue` 无 assignee ⇒ issue `open`、task `open`（不回退）；
3. `append_task(assignee=…)` 到 `open` issue ⇒ issue `assigned`；`append_task` 到 `reopen` issue ⇒ 保持 `reopen`（既有分支不动）；
4. `reassign(open task → someone)` ⇒ issue `assigned`；`dispatch` 同；
5. `reassign(to_uid="")` ⇒ 任务 `assigned→open`、issue 回 `open`；`decline` 同；
6. `claim` ⇒ task `in_progress` 且 issue `in_progress`（从 `open` 与从 `assigned` 两条）；
7. `claim` on `reopen` issue ⇒ issue 仍 `reopen`（保守口径）；
8. `release_claim`（唯一 claim）⇒ issue 回 `open`；另有 `assigned` 任务 ⇒ 回 `assigned`；
9. 租约过期 / `revoke_account` ⇒ 同 8（`allow_downgrade=True` 的路径）；
10. `cancel_task` / `refuse_task` 最后一个任务 ⇒ issue 按聚合回 `open`；一个任务被 resolve（`in_progress` issue）⇒ **不**降级（负向）；
11. `move_task` ⇒ 源 issue 重算、目标 issue 重算（各断言一次）；
12. `resolved` / `reviewed` / `accepted` / `done` / `archived` / `reopen` 的 issue 不被投影改（参数化负向）；
13. `_maybe_auto_resolve_issue` 在 `assigned` 上可自动收口（开关 ON、任务已 resolved）；
14. `claim` 失败（409）不留投影变化。

`tests/test_api_ops_write.py` / `tests/test_issues_api.py`
15. `POST /v1/projects/{id}/issues`（带 assignee 任务）⇒ 201 体里 `status='assigned'`；
16. `GET /v1/projects/{id}/issues?status=assigned` 只返回这些；`?status=open` 不包含它们；
17. `POST /v1/.../status-corrections {target_status:'assigned'}` ⇒ 200（目录含它）。

`tests/test_workflow_foundation.py` / `tests/test_migration.py` / `tests/test_flow_reopen_guard.py`
18. fresh DB：`len(workflow_statuses) == 8`、`assigned` 行 `builtin=1`；迁移边含 `start_assigned` / `resolve_assigned`、角色行 2 条；
19. legacy 自愈库同 18（`_WORKFLOW_FOUNDATION_SEED_SQL` 与迁移同构）；
20. 迁移 073：旧库 `open` + `assigned` 任务 ⇒ `assigned`；`open + assignee` 任务 ⇒ 任务 `assigned`；重跑幂等；`revision` +1；
21. `ISSUE_STATUS_WRITERS` 含 `("flow/commands.py", "_project_issue_status")`；未登记时守卫扫红（反证）；
22. `status_semantics` 的 `story` 字典含 `assigned`；`SEMANTICS_VERSION` 已变。

### 5.2 #541（卡 C）

`tests/test_api_write_denial_audit.py`
1. `claim_task` 已被领取的任务 ⇒ 409 `already_claimed` ⇒ `api_rejections` 一行：`request_id == X-Request-Id`、
   `code='already_claimed'`、`actor_uid`=失败方、`resource_id`=任务 id、`endpoint='/v1/tasks/{taskId}/claims'`、`response_status=409`；
2. `reassign` 带过期 `If-Match` ⇒ 409 `version_conflict` ⇒ 一行；
3. 400 `invalid_argument`（body 未知字段 / 非 JSON）⇒ 一行；
4. 401 ⇒ **零行**；未路由 404 / 405 ⇒ **零行**；
5. 403 `forbidden_role` ⇒ `write.denied` **一行**、`api_rejections` **零行**（无重复）；
6. `test_business_conflict_is_not_audited` 契约变更：改为断言 `domain_events` 零行 + `api_rejections` 一行；
7. 审计库只读 / 打不开 ⇒ 响应仍是原 409（不变成 500），有 WARNING；
8. `_idem_abort` 不变：被拒请求同 key 重放仍成功（幂等语义不变）。

`tests/test_api_audit_rejections.py`（新增）
9. 读端点按 project / since / until / code / actor_uid / resource_id / request_id 过滤逐条；
10. 游标分页稳定（`occurred_at_ms DESC, id DESC`，翻页不重不漏）；`limit` clamp；未知参数 400；
11. 权限：maintainer 200；developer 403 `forbidden_role`（+ `read.denied` 一行）；非成员 404 `project_hidden`；
12. prune：过 TTL 的行被删、近期行保留；超 `max_rows` 删最旧；重复 prune 幂等；
13. 契约：`len(contract_operations()) == 197`；契约 conform 测试过；`auth` 缺省 401 不落表。

---

## 六、实现拆分建议

| 卡 | 范围 | 依赖 | 估时 | 备注 |
|---|---|---|---|---|
| **A · #540-M1** | 迁移 073 + `_WORKFLOW_FOUNDATION_SEED_SQL` / `BUILTIN_STATUS_KEYS` / `_BUILTIN_DEFAULT_TRANSITIONS` / `lifecycle_vocabulary` / `status_semantics` + 投影写手 `_project_issue_status` + 8 个触发点接线 + `create_issue` 任务 status 修复 + `_unfinished_archive_note` 枚举 + `ISSUE_STATUS_WRITERS` 登记 + 单测（§5.1 1–14、18–22） | 无（需 schema review） | ≈1.5 人日 | 唯一有迁移的卡；生产库副本回填演练 |
| **B · #540-M2** | 读面契约描述 / `api-v1.yaml` / `status-semantics` 版本 / `docs/design/work-item-status-and-roles.md` 口径对齐 / release notes 草案 + 读面与纠错测（§5.1 15–17） | A | ≈0.5 人日 | 可与 A 合并成一张，若 review 要求拆则分 |
| **C · #541** | `api_rejections` 表 + `insert_rejection` + prune + `_write_operation` 单点 + 参数传递 + `_write_resource` 补 `projectId` + 读端点 + 契约 + 操作数断言 + CLI + 文档 + 测（§5.2） | 无 | ≈1 人日 | 零迁移，优先合 |

- **建议合入顺序**：C → A → B（或 A+B 合并一张卡）。
- **本版不做**：5xx 记录、读侧 4xx 记录、access log、`domain_events` 与 `api_rejections` 联合读面、自动化触发器目录扩 `issue.status_projected`。

---

## 七、总验收

- 本文档含结论（§零）、两项的逐条决策（§一 / §二）、风险（§四）、测试清单（§五）、拆分（§六）；
- `bash scripts/check-docs.sh .` 通过（本文件已在 `docs/README.md` 登记，链接可解析）；
- 卡 A / B / C 各自的验收见 §1.8 / §5.2，逐条可测；
- 单 commit docs-only（本卡）。

---

## 八、落地记录（0.8.2 · 卡 A，随实现 PR 补记）

- **迁移 073** `src/shepherd/migrations/073_issue_assigned_status.sql`：第 8 个内置状态 `assigned`
  （`workflow_statuses`，`builtin=1`）+ `start_assigned` / `resolve_assigned` 两条默认边 + 两条 `handler`
  角色行 + 两份回填（`flow_tasks` `open + assignee` 扶正、`issues` `open` → `assigned`）；`INSERT OR IGNORE`
  + `WHERE status = 'open'` ⇒ 幂等。运行时由 `flow/db.py::_ensure_issue_assigned_status()`
  （`schema_flags.issue_assigned_status_v1` 一次性标记）自愈，生产 flow.db 不跑 `MigrationRunner`；
  `_WORKFLOW_FOUNDATION_SEED_SQL` 同步 seed（8 状态 / 16 边）。
- **同步清单**：`flow/workflow_config.py::BUILTIN_STATUS_KEYS`（7 → 8，`_builtin_statuses()` 也补行）/
  `flow/status_policy.py::_BUILTIN_DEFAULT_TRANSITIONS`（14 → 16）/ `flow/lifecycle_vocabulary.py`
  （`STATUS_ASSIGNED` + 回落动作 start / resolve）/ `api/status_semantics.py`（story 字典补 `assigned`，
  `SEMANTICS_VERSION` 2026-11-25 → 2026-12-29）/ `flow/completion.py`（`STATUS_ASSIGNED` 进
  `_RESOLVE_FROM_STATUSES`）。
- **投影写手** `flow/commands.py::_project_issue_status(conn, *, issue_id, subject, project_id, trigger,
  task_id, task_key, allow_downgrade_from_in_progress, request_id, idempotency_key, now_ms)`：
  只对 `open / assigned / in_progress` 生效；聚合口径 `in_progress > assigned(assignee 非空) > open`；
  `UPDATE … AND status = ? AND revision = ?` 乐观条件 + `revision + 1`；0 行静默返回；发
  `issue.status_projected`（payload `trigger / from_status / to_status / task_id / task_key`）。
  已登记 `tests/test_flow_reopen_guard.py::ISSUE_STATUS_WRITERS`。
- **触发点接线**（§1.3 表）：`create_issue`（出生态直接按聚合算 + 任务行写 `status` + 响应回显，D-540-4）/
  `append_task` / `reassign` / `decline` / `dispatch` / `claim` / `release_claim` / `revoke_claims` /
  `_expire_claims` / `move_task`（源 `allow_downgrade=True` + 目标各一次）/ `_stop_task`（cancel / refuse，
  `allow_downgrade=True`）/ `record_task_resolved` / `_decide_acceptance`（均不降 `in_progress`）。
  `_maybe_auto_resolve_issue` 硬判由 `in_progress` 放宽为 `in_progress | assigned`。
- **归档提示**：`gateway/run_feishu.py::_unfinished_archive_note` 枚举补 `assigned`。
- **可达性 / 重绑资格（设计补记）**：默认策略**没有** `open → assigned` 的人迁移边（§1.2），
  但 `workflow_config.reachable_statuses` 原本只沿迁移边走 BFS ⇒ `assigned` 在 default 里
  「不可达」：克隆 default 会在源策略校验上 400 `unreachable_status`，存量 `assigned` Issue
  也无法重绑（`policy_status_nodes` 不含它）。补法：`status_policy.PROJECTION_EDGES =
  (("open", "assigned"),)`（**投影边**，唯一投影写手写入，不是人迁移），`reachable_statuses`
  在策略**自身引用了目标状态**时把投影边算进图里（没引用 `assigned` 的自定义策略不受影响）。
  校验器与重绑判据仍共用同一支 `reachable_statuses`，默认策略节点集 = 8 个内置状态。
- **迁移基线** `docs/design/migration-baseline.md`：补 0.8.2 · #540 条目，`latest_schema_version()` 口径
  072 → 073（runtime latest 仍 038、基线 043）；§五 验证清单不变。
- **生产库副本演练**（`scripts/flow-db-migration-rehearsal.py`，只读源 + 副本，不改生产）：源库 3.9 MB
  `mode=ro` 复制 → 副本连跑两次 `ensure_schema()` ⇒ 第 2 次逐表零变化（幂等），源库 size / mtime / sha256
  未变；副本上 Issue `open → assigned` 1 条（`revision` 0 → 1）、任务行 `open + assignee` 0 条（生产无此形态）。
  脚本同步两处：`_ALLOWED_ISSUE_STATUS_TRANSITIONS` 记 `open → assigned` 为合法 Issue 机械改写（此前的
  「分布变化即失败」判据会把 073 的回填误报）；`schema_flags` 既有标记判据由「前缀逐字相同」改为
  「既有标记仍在」（按 name 排序读回时新标记插在中间，旧判据会把任何新 flag 误报成删除）。
  遗留：演练脚本的「legacy 绑定 origin 回填」判据对生产存量仍报 1 条（`legacy 31 / native 3`，期望 34）——
  该断言在基线提交上同样报红（生产本来就有 3 条 native 绑定），与本迁移无关，未改。
- **演练观察（按设计字面执行）**：副本里那 1 条变 `assigned` 的 Issue 同时带着一个 `in_progress` 任务
  （0.8.2 之前 Issue 状态不随任务投影，故它一直是 `open`）。按 §1.6 SQL 字面，回填只做 `open → assigned`；
  该 Issue 在下一次投影触发（claim / release / resolve 等）会按聚合升到 `in_progress`。
  若希望回填直接按聚合（`in_progress` 优先），属于设计变更，另行评估。
- **测试**：`tests/test_flow_commands.py`（§5.1 1–14，`test_540_*` 15 条）/ `tests/test_workflow_foundation.py`
  （§5.1 18–22：fresh / legacy 自愈 / 迁移 073 回填与幂等 / 语义字典）/ `tests/test_flow_reopen_guard.py`
  （登记 + 反证）/ `tests/test_status_policy.py` / `tests/test_workflow_config_api.py` /
  `tests/test_schema_baseline.py` / `tests/test_migration_upgrade_window.py`（数量断言同步）。
  §5.1 15–17（读面 / 过滤 / 纠错）与 `api-v1.yaml`、`work-item-status-and-roles.md`、release notes 属卡 B。
