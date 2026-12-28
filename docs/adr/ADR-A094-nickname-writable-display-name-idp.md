# ADR-A094: 身份新增可写 nickname，display_name 保持 IdP 真源（#386）

- **ID**：ADR-A094
- **Date**：2026-12-23
- **Status**：accepted（落地 [unified-uid](../design/unified-uid.md) §4.1、[agent-ownership](../design/agent-ownership.md) §6.1、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/identity_store.py`、`src/shepherd/api/app.py`、`src/shepherd/api/errors.py`、`tests/test_api_identity_nickname.py`）
- **Context**：0.5.2 第 4 项（#386）。门户若在本地改名，同一身份会在 Issue 列表 / 详情 / 审批卡出现两个名字。需要持久化「用户选择的展示名」。备选：(1) 直接改 `identities.display_name` —— 否决：它仍是 IdP / enrollment 同步真源，改写会被下次同步覆盖且丢失来源；(2) 在 API 之外新开一张展示名表 —— 否决：身份投影多一个真源，归属 / 解析 / 读面要二次拼装；(3) 新增独立列 `nickname`（本决定）。
- **Decision**：
  1. **独立列**：`identities.nickname TEXT NOT NULL DEFAULT ''`；`display_name` 不改写。展示优先 `nickname`，为空回落 `display_name`。
  2. **自愈**：新库在 `identity_store._SCHEMA` 建列；老库由写侧 `IdentityStore._ensure_schema()` 经 `PRAGMA table_info` + `ALTER TABLE ... ADD COLUMN` 幂等补列；只读路由不建库 / 不建表 / 不 ALTER，缺列时按空串读。无 flow 迁移号，flow latest 不变。
  3. **写路径**：新增 `PATCH /v1/identities/{uid}`，只收 `{"nickname": "<str>"}`；本人或 active agent 的人工 owner 可写，其余 403 `forbidden`（`details.reason=identity_nickname_forbidden`）；不存在 404 `identity_not_found`（不创建身份）；`""` 清除；trim / ≤80 字符 / 禁控制字符与换行 / 不得等于 uid；校验失败 400 `invalid_argument`。响应与 `GET /v1/identities/{uid}` 同形状。写身份账本、不经过 `flow/commands.py`，登记在 `_OWNERSHIP_WRITE_HANDLERS`（与归属类写操作一致）。
  4. **存储纪律**：专用 `set_nickname` 只改 `nickname` + `updated_at`；`upsert_identity` 永不把 `nickname` 覆盖回空（保留用户值）。
  5. **读面**：`GET /v1/identities/{uid}` 与 `POST /v1/identities/resolve` 每项恒带 `nickname`（`exists:false` 最小投影给空串），`owner_uid` / `owner_display_name` 逻辑不变。
  6. **审计**：身份账本没有通用事件表，本轮不新增、不伪造审计记录。
- **Consequences**：旧客户端忽略新增字段即可；既有 `display_name` / `handle` / owner 字段语义不变；写路由需要可写的 `identity.db`（只读部署形态下会被权限拦住，属部署面既有写面约束）。不新增配置键 / 环境变量 / 依赖 / flow 迁移。
- **Related**：[unified-uid](../design/unified-uid.md)、[agent-ownership](../design/agent-ownership.md)、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/identity_store.py`、`src/shepherd/api/app.py`
