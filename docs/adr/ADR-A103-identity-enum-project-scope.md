# ADR-A103: #425 身份枚举只做「项目范围」—— 不新造系统级角色、不绑 `last_seen_at`、扫描有上限

- **ID**：ADR-A103
- **Date**：2026-12-28
- **Status**：accepted（0.7.2 落地，契约 `GET /v1/projects/{projectId}/identities`；第 2、3 点由同日「#425 D0 —— 全局身份目录用 app 能力标签 `identity:directory:read`、`last_seen_at` 落账本」条目取代：`GET /v1/identities` 与 `last_seen_at` 在 0.7.3 补上；本条的 project 范围枚举口径继续有效）
- **Context**：#425 要求补「身份集合读面」（现有点读 / 批量 resolve / 外部 lookup 都不能枚举）并加 `last_seen_at`，提案是 `GET /v1/identities?kind=&status=` 加「platform-admin 见全部」。核代码后两处前提不成立：① 内核没有 platform-admin —— `authz.ROLE_ORDER` 只有四级**项目**角色，把整库目录挂在它下面等于要么新造一套系统级授权模型，要么退化成「任何登录者枚举全库身份 + owner 关系」；② 内核不记录「最新认证活动」—— `authenticate()` 是纯读，`last_seen_at` 需要新列 + 认证热路径写库（限频 / 写放大），与身份账本的只读契约冲突。备选：(a) 全库枚举 + 新系统角色 —— 否决：授权模型是另一件事，会把可立刻交付的读面拖进大改；(b) `GET /v1/identities?project_key=` —— 否决：项目键二义（`projects.name` vs `projects.project_key`），且无项目范围的入口本身放大隐私面；(c) 项目子路径 + 复用 `project:read`（本决定）。
- **Decision**：
  1. 只加**项目范围**枚举 `GET /v1/projects/{projectId}/identities?kind=&status=&limit=&cursor=`，**不加** `GET /v1/identities`。权限复用 `project:read`（与 `/members` 同口径）：非成员 / 项目不存在 ⇒ 404 `project_not_found`（两者响应逐字相同，不泄露存在性）。不新造 `identity:read`、不新造系统级角色。
  2. 不绑 `last_seen_at`：不返回该字段、不建列（写路径另立设计）。
  3. 跨库分页：主游标 = `project_members` 既有 keyset `(granted_at_ms, id)`（排除已撤销），身份账本另库不能 JOIN ⇒「成员行分页 → 整窗一次批量投影」。单次请求扫描上限 200 行；过滤命中率低时页可不足 `limit`（可为空）并带 `next_cursor`（游标指向最后一条已检查成员行）—— 无界续扫被排除在契约之外，调用方按游标继续即可。
  4. 游标 scope 绑 `(projectId, viewer_uid, kind, status)`；`kind` 只认 `human` / `agent`（`app` 不属成员目录），`status` 用账本合法枚举 `active` / `disabled`；未知参数 400。
  5. 条目 = `GET /v1/identities/{uid}` 同形状投影（含可见 `attributes`，复用 §9.2 裁剪）+ `project_role`；成员在成员表但账本缺行的（`exists:false` 最小投影）照旧出现并带 `project_role`。
- **Consequences**：workbench 的「项目成员 / 智能体列表」改为一次分页读面，不再要求调用方先知道所有 uid；全库目录与活跃时间留白（各需一次新设计）。代价：过滤选择性高时客户端要多翻几页（契约写明短页 + `next_cursor`）；`IdentityProjection` 的 `attributes` 恒定键此前只在实现里，这次回填进契约。
- **Related**：[account-identity](../design/account-identity.md) §6.2、[access-and-membership](../design/access-and-membership.md) §3.2、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/api/reads.py`（`list_project_identities`）、`src/shepherd/api/app.py`（`_project_identities`）、`tests/test_api_project_identities.py`、ADR-A104
