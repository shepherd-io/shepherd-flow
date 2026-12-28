# ADR-A095: Issue 列表页的任务计数走聚合读面，不再逐行 detail GET（#384）

- **ID**：ADR-A095
- **Date**：2026-12-23
- **Status**：accepted（落地 [api-and-state-integrity](../design/api-and-state-integrity.md) §7.8、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/api/app.py`、`src/shepherd/api/reads.py`、`tests/test_api_issue_task_counts.py`）
- **Context**：0.5.2 第 1 步（#384）。Issue 列表页每行调一次 detail GET 取任务进度是 N+1；批量 identity 读面已由 #377 的 `POST /v1/identities/resolve` 提供，缺的只有任务计数这一项。备选：(1) 列表投影里直接带任务计数 —— 否决：`GET /v1/projects/{projectId}/issues` 的分页投影会被按状态分组计数撑大，且计数与 Issue 筛选条件（status/type/version）无关地每页都要重算；(2) 新增 `GET /v1/identities?uids=` 顺带补 —— 否决：#377 已定 `POST /v1/identities/resolve`，再造一条读路径是重复；(3) 逐行 `GET /v1/issues/{id}` 客户端并发 —— 否决：N+1 不消失，只是从串行变并发。
- **Decision**：
  1. **独立 page-level 聚合读面**：`GET /v1/projects/{projectId}/issue-task-counts?issueIds=id1,id2,...`。`issueIds` 必填、逗号分隔；原始项最多 200（含重复项，超限 400）、去空白后不得有空项（400）；重复 id 去重并保留首次出现顺序。未知 / 重复 query 参数 400。
  2. **响应 `{"items": [...], "missing_ids": [...]}`**：`items` 与 `missing_ids` 都按去重后请求顺序，不交且并集等于请求去重后的 id 集合。可见但无任务的 Issue 出现为 `task_total: 0` 且 `task_by_status: {}`；不可见 / 不存在 / 属于别的项目一律进 `missing_ids`，三者不可区分（不泄露存在性）。
  3. **计数语义与真源同源**：`task_done` 复用 `phase_graph.TASK_COMPLETE_STATES`（resolved / legacy_done / done），不在契约或读面硬编码状态名；`task_total` 是所有状态计数；`task_cancelled` 是 `cancelled` 计数；`task_by_status` 只含实际出现的状态。
  4. **可见性与计数同一条 SQL**：复用 `list_issues` 的授权门（查询内 `EXISTS (project_members …)` + `_role_placeholders(action)`，action 取 `issue:read`），`issues LEFT JOIN flow_tasks` 一条查询同时完成可见性过滤、零任务补齐与按状态计数；不先查任务再鉴权，不做 N+1。只读：零写 SQL、不新增迁移、不改 flow schema。
- **Consequences**：列表页从「每行一次 detail GET」变成「每页一次聚合读」，查询数不再随页大小线性增长。契约多一个只读操作（`IssueTaskCount` / `IssueTaskCountsPage` 两个 schema）。"不可见 / 不存在"合并进 `missing_ids` 意味着客户端无法区分二者（与既有读面的 404 不泄露口径一致）。无 schema 迁移，无新增配置键。
- **Related**：[api-and-state-integrity](../design/api-and-state-integrity.md)、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/api/reads.py`、`src/shepherd/api/app.py`、`tests/test_api_issue_task_counts.py`
