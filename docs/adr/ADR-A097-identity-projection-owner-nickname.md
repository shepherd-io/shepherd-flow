# ADR-A097: 身份投影补 `owner_nickname`，owner 标签一次读拼齐（#397）

- **ID**：ADR-A097
- **Date**：2026-12-24
- **Status**：accepted（落地 [agent-ownership](../design/agent-ownership.md) §六.1、[access-and-membership](../design/access-and-membership.md) §三、[unified-uid](../design/unified-uid.md) §4.1、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/identity_ownership.py`、`src/shepherd/api/app.py`、`tests/test_api_identity_owner_nickname.py`）
- **Context**：0.5.3 第 1 项（#397）。身份投影已有自身的 `nickname`（#386）与 agent 的 `owner_display_name`（#377），但**没有 owner 的 `nickname`** —— 按 #386 的展示规则（`nickname` 优先、回落 `display_name`）拼「owner 昵称 + agent 昵称」标签时，客户端读完 agent 还得按 `owner_uid` 再逐个补查一次（N+1，只能自己加 TTL 缓存掩盖）。数据本来就在 `identities` 的同一行里，只是没投影。备选：(1) 客户端继续补查 —— 否决：每个消费方都要重写一遍 TTL 缓存；(2) 新增批量「按 owner 取昵称」端点 —— 否决：多一个端点、多一次往返，且仍要客户端自己拼；(3) 投影里加 `owner_nickname`（本决定）。
- **Decision**：
  1. **投影新增 `owner_nickname`**：`GET /v1/identities/{uid}` 与 `POST /v1/identities/resolve`（共用 `_identity_projections`）每项恒带该键，含 `exists:false` 最小投影（空串）。取值与 `owner_display_name` 逐字同条件：`kind == "agent"` 且 `agent_ownership` 为 **active** 时取 owner 的 `identities.nickname`；无 active owner / revoked / unbound / 人类 / app / 不存在 ⇒ `""`。
  2. **同一次查询取回**：`identity_ownership` 新增 sibling helper `identity_names_of()`（返回 `IdentityNames(display_name, nickname)`），仍是**一条** `SELECT uid, display_name, nickname FROM identities WHERE uid IN (…)`，列存在性逐列走既有 `guard.table_columns`（老库缺 `nickname` ⇒ 空串，不建列、不 ALTER、不建库）。`display_names_of()` 委托它，入参 / 返回形状 / 语义不变。
  3. **`owner_display_name` 语义不变**（仍是 owner 的 `identities.display_name`）；客户端 owner 标签展示顺序 `owner_nickname` → `owner_display_name`（与 #386 的 `nickname` → `display_name` 同一条规则）。
  4. **边界**：不加 `owner_handle`，不改鉴权面（owner 字段本已对所有已登录调用者可见，昵称与 `display_name` 同级），不加迁移号 / 配置键。
- **Consequences**：批量 resolve 的查询次数不随 agent / owner 数增长（每批 owner 名一次查询，与 #377 时相同）；旧客户端忽略未知字段即可；老库只读路由仍不 ALTER。无 schema 迁移，无新增写路径。
- **Related**：[agent-ownership](../design/agent-ownership.md)、[access-and-membership](../design/access-and-membership.md)、[unified-uid](../design/unified-uid.md)、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/identity_ownership.py`、`src/shepherd/api/app.py`
