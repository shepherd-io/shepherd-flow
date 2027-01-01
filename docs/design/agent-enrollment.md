# 智能体自助注册（可信 issuer 断言 + bootstrap 凭据）

> 范围：可信 issuer 注册入口 + 幂等原子身份/映射 + 绑定前 bootstrap 凭据；
> bootstrap 最小权限路径 + 绑定后短票换取 + 撤销回收；MCP 侧对新旧映射的解析兼容。
>
> 🔗 **另有 0.9.1 owner HTTP 开通 / 重置入口（[ADR-A112](../adr/ADR-A112-provisioning-agent-identity-http.md)）**：active human 可以直接 `POST /v1/identities` 建 agent 身份、`POST /v1/agents/{agentUid}/keys` 铸长期 key、`.../keys/rotate` 无旧 key 重置（见 [agent-ownership.md](agent-ownership.md) §6.5）。**本文件的邀请码 / `POST /v1/agent-enrollments` / request→confirm / bootstrap exchange 链路不变** —— 是「既有 agent 自助注册」那一条，两条入口并存。

## 一、为什么需要这条入口

旧状态里没有内核身份、也没有归属绑定的新智能体进不来：门户换票只给**已存在的人类**换票，
`flow/credentials.py::mint_key` 对 `kind=agent` 强制要求 active 归属绑定（否则
`OwnershipRequired`）。本段用「**可信 issuer 断言**」打破这个鸡蛋循环：

1. 受信任的 issuer / integration service 用共享密钥签发一条短 TTL 的 HS256 JWT；
2. 智能体携带该断言调用 `POST /v1/agent-enrollments`；
3. 内核验签后，在**同一个事务**里查映射 → 建身份 → 建映射（幂等）；
4. 返回一次性 bootstrap 凭据（`aud = shepherd-ownership-bootstrap`），供绑定前
   的归属申请 / 后续 exchange 使用（本段只交付凭据本身，见「边界」）。

本接口**不建号以外不赋权**：不产生任何 grant，不改变现有五级 gate，也不新增数据库表
（复用 `identities` / `account_bindings` / `agent_keys`）。

## 二、配置

| 环境变量 | 用途 | 缺失行为 |
|---|---|---|
| `SHEPHERD_IDENTITY_ISSUERS` | issuer / tenant 白名单（与只读解析共用同一份登记表） | 空表 ⇒ 未知 issuer 一律 403 `unknown_issuer` |
| `SHEPHERD_AGENT_ENROLLMENT_SECRETS` | JSON 映射 `"<issuer>:<tenant>" -> secret 或 [secret, ...]`（列表用于轮换） | 未配置 / 坏 JSON / 空对象 ⇒ **整体 fail closed**，入口 503 `enrollment_not_configured` |

```bash
# /etc/shepherd/api.env（与 SHEPHERD_PORTAL_SECRET 同一份文件）
SHEPHERD_IDENTITY_ISSUERS='{"workbench": ["acme", "globex"]}'
SHEPHERD_AGENT_ENROLLMENT_SECRETS='{"workbench:acme": ["<new-secret>", "<old-secret>"]}'
```

- 密钥按 `(issuer, tenant)` 精确匹配；列表里任意一把验签通过即通过（轮换时新旧并存）。
- 登记表里有该租户、但密钥表没有该 `issuer:tenant` ⇒ 同样 503 fail closed。
- 密钥只放环境文件（0600/0640），不进日志、不落库、不回显。

## 三、入口与断言

### 3.1 `POST /v1/agent-enrollments`

- **不走普通 bearer 鉴权**：与 `POST /v1/auth/exchange` 同级，按公开路由特例接入
  （`_READ_ROUTES` 中 `public=True` 的 handler 分支）；调用方凭断言头证明。
- 请求头 `X-Shepherd-Issuer-Assertion`：HS256 compact JWT（`header.payload.signature`）。
  仅用 Python 标准库 `hmac` / `hashlib` 验签，不引入 JWT 依赖。
- 请求体：可为空或 `{}`；**任何字段都拒绝**（`uid` / `kind` / `owner_uid` /
  `status` / `grants` 等身份字段 ⇒ 400 `client_supplied_identity`，其余 ⇒ 400
  `unknown_body_field`）。身份字段只从已验签断言取。

### 3.2 claims 与校验

必填 `iss`、`tenant`、`sub`、`iat`、`exp`、`jti`；可选 `display_name`、`handle`。

- header `alg` 必须是 `HS256`（其他算法 ⇒ 400 `invalid_assertion`，`reason=assertion_alg_unsupported`）。
- `iss` / `tenant` 是登记名 slug（小写）且必须同时在 `SHEPHERD_IDENTITY_ISSUERS` 里：
  未知 issuer ⇒ 403 `unknown_issuer`；租户不在登记表 ⇒ 403 `tenant_not_allowed`。
- `sub` 原样匹配（不折大小写）；`iss/tenant/sub` 形状复用于
  `identity_lookup.normalize_key` 的同一套校验。
- TTL：`exp - iat ≤ 120` 秒（超过 ⇒ 400 `invalid_assertion`，`reason=ttl_too_long`）；
  `exp ≤ iat` ⇒ `ttl_invalid`。
- 时间窗允许小 skew（30 秒）：`exp + skew < now` ⇒ 401 `assertion_expired`；
  `iat - skew > now` ⇒ 401 `assertion_not_yet_valid`。
- 签名不对 ⇒ 401 `assertion_signature_invalid`；缺断言头 ⇒ 401 `assertion_missing`
  （均为 `unauthorized` + `details.reason`）。
- `jti` 必填且**进程内**做有界 TTL 重放拒绝：同一 `(iss, tenant, jti)` 在有效窗口内
  再次出现 ⇒ 409 `assertion_replayed`。缓存上限 4096 条，过期自动清理，满时淘汰最旧。

> **多进程边界（必须知悉）**：重放缓存是**进程内**内存结构（`agent_enrollment.py`）。
> API 若以多 worker / 多实例横向扩展且没有粘滞会话或共享存储，重放窗口只在单个进程内
> 生效 —— 需要跨进程防重放时，应在入口前增加共享存储（Redis 等）或在 LB 上做路由，
> 本实现**不静默忽略 jti**，单进程语义是明确的。同一断言被并发提交时，只有一个请求
> 能通过 jti 登记，其余 409。

## 四、幂等身份 + 映射（同一事务）

`identity_store.IdentityStore.enroll_external_agent` 在同一个 `BEGIN IMMEDIATE` 事务里
完成「查映射 → 建身份 → 建映射」：

- 映射键固定：`channel = "<issuer>:<tenant>"`、`claim = "agent"`、`external_id = sub`、
  `scope = "tenant"`。
- **active 映射 + active `kind=agent` 身份** ⇒ 复用同一 `uid`：不新建身份、不改绑、
  不改写绑定元数据；重复 enrollment 返回同一 `uid` + **新** bootstrap 凭据。
- **已有映射但**：映射已撤销 ⇒ 403 `enrollment_mapping_revoked`；指向非 agent ⇒
  403 `enrollment_not_agent`；身份 disabled ⇒ 403 `identity_disabled`；指向不存在的
  uid ⇒ 409 `identity_binding_dangling`。**不复活、不改绑、不按 handle/display_name 合并**。
- **无映射** ⇒ 新建 `kind="agent"` 身份（`handle` 仅当断言提供，`display_name` 同，
  `framework=issuer`）并写映射，同一事务；失败整笔回滚，不留孤儿身份。
- **handle 冲突**（被任何既有身份占用）⇒ 409 `enrollment_handle_conflict`，绝不把
  既有 handle 认领给新身份，也不产生新身份。
- **并发**：`BEGIN IMMEDIATE` 串行化，同一三元组并发只产生一个 `uid` 和一条映射；
  后到者看到已提交映射后复用同一 uid。

`create_identity` / `bind` 的外部语义不变；新方法复用内部连接与事务，事务边界由本方法保证。

## 五、bootstrap 凭据

`flow/credentials.py` 新增：

- `AUDIENCE_OWNERSHIP_BOOTSTRAP = "shepherd-ownership-bootstrap"`（专用受众）。
- `mint_enrollment_key(conn, uid, *, ttl_seconds=None, now_ms=None) -> (token, expires_at_ms)`：
  `label="enrollment"`、`owner_uid=""`、`authz_epoch=0`、`authz_revision=0`；
  TTL 缺省 900 秒、夹在 `[60, 3600]`；**只允许 enrollment 路径调用**。
- 普通 `mint_key` 对未绑定 agent 的 `OwnershipRequired` 行为**一字不改**（有回归用例）。

响应（200，新建与复用统一形状）：

```json
{
  "uid": "<16 位 uid>",
  "kind": "agent",
  "status": "active",
  "enrollment": {
    "token": "shepk_...",
    "aud": "shepherd-ownership-bootstrap",
    "expires_at_ms": 1760000000000
  }
}
```

明文只在本次响应出现一次：不落日志、不回显 secret / claims / 内部证明材料。

### 5.1 bootstrap 最小权限路径（#93b）

`aud = shepherd-ownership-bootstrap` 只在这三条路径被接受（其余端点拿到 bootstrap
凭据一律 401 `audience_mismatch`，不依赖「恰好没关归属 gate」这种偶然安全）：

1. `POST /v1/agents/{agentUid}/ownership-requests`（已有 `check_ownership=False`）；
2. `GET /v1/agent-ownership/requests/{requestId}`（第二个且仅有的例外：
   `check_ownership=False`，发起 agent 本人用 bootstrap 读自己的申请；目标 owner
   human 仍用普通受众读取；可见性仍按 `who.uid == row.agent_uid` /
   `who.uid == row.target_owner_uid` 限定）；
3. `POST /v1/auth/agent-exchange`（见 5.2）。

这三条路径仍全判：凭据有效（未吊销 / 未过期 / 受众在允许集合内）、账号 active、
`kind=agent`、路径 uid 与凭据 uid 一致。bootstrap **不能**读 grants、不能调任务 /
项目接口、不能 confirm / reject / 撤销 / 改授权。

### 5.2 绑定后短票换取 `POST /v1/auth/agent-exchange`（#93b）

按门户换票的特例路由模式接入（公开路由，自己解析 bearer）。只对 `kind=agent` 生效：

- 输入凭据两种：
  - `aud=shepherd-ownership-bootstrap` 的 bootstrap 凭据：归属绑定必须已 active；
    成功后**原子消费**本次出示的那把 bootstrap（并发出示同一把时只有一个赢家）；
  - 普通内核受众的现有 agent 凭据：归属必须 active，且凭据
    `authz_revision == 当前 binding.revision`（版本不一致 ⇒ 403 `authz_stale`，
    旧票不能换新）；owner 与绑定不一致 ⇒ 403 `owner_mismatch`。
- 无 active 绑定 ⇒ 403 `agent_not_bound`（exchange 端点上不是 404：调用方已有凭据，
  拒的理由是它自己的归属状态）；身份非 active ⇒ 401 `account_disabled`；非 agent
  ⇒ 403 `forbidden`（`reason=kind_not_agent`）。
- 按当前 revision 用普通 `mint_key` 铸造内核受众短票（默认 900 秒，夹在
  `[60, 3600]` 秒），返回 `token` / `token_type` / `uid` / `aud` / `ttl_seconds` /
  `expires_at_ms`。请求体只接受可选 `ttl_seconds`；**不提供**任何 `scope` 提权参数，
  不自动授予 owner / grants，不把 Flute 声明的角色带进内核。
- 普通 `mint_key` 的归属派生规则一字不改。

### 5.3 撤销回收（#93b）

归属 revoke（API `DELETE /v1/agents/{agentUid}/ownership` 与 CLI
`shepherd ownership revoke`，含 `--admin`）时，除 `status=revoked` + `revision += 1`
外，还吊销该 uid 名下**未过期**的 `label=enrollment` / `aud=shepherd-ownership-bootstrap`
凭据（`flow/credentials.py::revoke_enrollment_keys`），避免「撤销 → 重新绑定」后旧
bootstrap 再次被兑换。普通业务凭据不批量吊销（它们靠 `authz_revision` 单调递增在运行时
判 `authz_stale` / `binding_revoked`）。**confirm 不回收 bootstrap**：agent 需要用
bootstrap 去换第一把业务票。

## 六、错误码一览

| HTTP | code | details.reason | 含义 |
|---|---|---|---|
| 503 | `enrollment_not_configured` | `enrollment_not_configured` | 未配置/坏配置密钥表（fail closed） |
| 400 | `invalid_assertion` | `assertion_malformed` / `assertion_alg_unsupported` / `claim_missing` / `claim_shape` / `claim_too_long` / `ttl_invalid` / `ttl_too_long` / `issuer_shape` 等 | 断言形状 / claims / TTL 非法 |
| 401 | `unauthorized` | `assertion_missing` / `assertion_signature_invalid` / `assertion_expired` / `assertion_not_yet_valid` | 断言认证失败 |
| 403 | `unknown_issuer` / `tenant_not_allowed` | — | 不在 `SHEPHERD_IDENTITY_ISSUERS` 白名单 |
| 403 | `enrollment_mapping_revoked` | `mapping_revoked` | 既有映射已撤销（不复活） |
| 403 | `enrollment_not_agent` | `not_agent` | 既有映射指向非 agent |
| 403 | `identity_disabled` | `disabled` | 身份已停用 |
| 409 | `assertion_replayed` | `assertion_replayed` | jti 重放 |
| 409 | `enrollment_handle_conflict` | `handle_conflict` | handle 被占用 |
| 409 | `identity_binding_dangling` | `binding_dangling` | 映射指向不存在的 uid（数据损坏） |
| 400 | `invalid_argument` | `client_supplied_identity` / `unknown_body_field` / `malformed_json_body` / `json_body_not_object` / `content_type` | 请求体带字段或形状非法 |

契约：`docs/contracts/api-v1.yaml`（`/v1/agent-enrollments` + `AgentEnrollment` schema +
上述错误码 enum）。

## 七、MCP 侧解析（新旧映射兼容）

智能体在 MCP 边缘用牧笛身份接入时，`src/shepherd/mcp/identity.py::resolve_session`
在 `account_bindings` 上做**双向**解析（只读，不新增表 / 列），同时认两种映射键：

- **新映射**（本入口写入）：`channel="<issuer>:<tenant>"`、`claim="agent"`、
  `external_id=sub`。Flute 侧的 issuer / tenant 由部署配置给出：
  `SHEPHERD_FLUTE_ISSUER`（缺省 `flute`）与 `SHEPHERD_FLUTE_TENANT`（缺省 `default`）。
  只按配置查找，**不猜 tenant**；配置值不是小写 slug（含 `:`）⇒ 显式报错，不静默降级。
- **旧映射**（`credentials bind-flute` 写入）：`channel="flute"`、`claim="default"`、
  `external_id=<牧笛 uid>`，兼容既有部署。

判定口径：

- 牧笛外部 id（牧笛 uid / 注册 `sub`）→ 内核 uid；内核 uid → 牧笛外部 id（供校验
  牧笛令牌）；两条都只取**活行**（`revoked_at` 为空）。
- 两条映射都活着且指向同一 uid ⇒ 可用；指向不同 uid ⇒ **显式错误**，绝不挑第一条。
  反向同理：同一内核 uid 的两条映射给出不同外部 id ⇒ 显式错误。
- 映射缺失 / 已撤销 ⇒ 视为未映射；目标内核身份非 `active`（含 `disabled`）⇒ 在建立
  session 之前拒绝（详见 [mcp-access.md](mcp-access.md) §二）。
- 已注册但未映射的牧笛账号：错误文案指向自助注册（`POST /v1/agent-enrollments`），
  并保留手工 `credentials bind-flute` 作为兜底提示。

## 八、端到端示例

以受信任 issuer `workbench` / tenant `acme`（登记表与密钥见 §二）为例。示例中的令牌
均为占位符；部署时按角色各自持有。

1. **issuer 签发断言，智能体自助注册**

   issuer 用共享密钥签发 HS256 断言（`iss` / `tenant` / `sub` / `iat` / `exp` / `jti`，
   TTL ≤ 120 秒），智能体带断言调用注册入口：

   ```bash
   curl -sS -X POST http://127.0.0.1:8767/v1/agent-enrollments \
     -H "X-Shepherd-Issuer-Assertion: <issuer-assertion-jwt>"
   ```

   响应返回内核 `uid` 与一次性 bootstrap 凭据：

   ```json
   {
     "uid": "<agent-uid>",
     "kind": "agent",
     "status": "active",
     "enrollment": {
       "token": "<bootstrap-token>",
       "aud": "shepherd-ownership-bootstrap",
       "expires_at_ms": 1760000000000
     }
   }
   ```

   重复调用返回同一 `uid` + 新 bootstrap 凭据（幂等，不产生重复身份）；未验签的
   断言不能注册，也不能认领既有身份。

2. **智能体用 bootstrap 提交归属申请**

   ```bash
   curl -sS -X POST http://127.0.0.1:8767/v1/agents/<agent-uid>/ownership-requests \
     -H "Authorization: Bearer <bootstrap-token>" \
     -H "Idempotency-Key: enroll-<uuid>" \
     -H "Content-Type: application/json" \
     -d '{"target_owner_uid": "<owner-uid>"}'
   ```

   返回 `202 {request_id, expires_at, claim_token}`。bootstrap 只被申请 POST、
   申请详情 GET（本人）与 exchange 三条路径接受（§5.1）；**确认前**不授予任何项目
   访问权限。

3. **指定人类在 workbench 确认（或由 owner 本人确认）**

   ```bash
   curl -sS -X POST http://127.0.0.1:8767/v1/agent-ownership/requests/<request-id>/confirm \
     -H "Authorization: Bearer <owner-kernel-token>" \
     -H "Content-Type: application/json" \
     -d '{}'
   ```

   内核校验调用者就是 `target_owner_uid` 本人；确认后绑定 active、`revision=1`，
   写入默认 self 授权。确认本身不授予项目访问 —— 项目权限由后续显式 grants 决定。

4. **智能体换取短 TTL 内核业务票并调用业务接口**

   ```bash
   curl -sS -X POST http://127.0.0.1:8767/v1/auth/agent-exchange \
     -H "Authorization: Bearer <bootstrap-token>" \
     -H "Content-Type: application/json" \
     -d '{"ttl_seconds": 900}'
   ```

   成功响应 `{token, token_type, uid, aud, ttl_seconds, expires_at_ms}`，本次出示的
   bootstrap 被原子消费。之后用这把短票调用业务接口（需该项目授权）：

   ```bash
   curl -sS http://127.0.0.1:8767/v1/agents/<agent-uid>/ownership \
     -H "Authorization: Bearer <kernel-short-ticket>"
   ```

   归属被撤销或授权漂移后，旧票的下一次受保护调用即被拒（`authz_stale` /
   `binding_revoked`）。

5. **经 MCP 接入（牧笛身份 → 内核 uid）**

   智能体不持有内核令牌，向 MCP 出示牧笛身份与牧笛令牌：

   ```bash
   SHEPHERD_MCP_AGENT=<牧笛 uid 或 handle> \
   SHEPHERD_MCP_FLUTE_TOKEN=<牧笛令牌> \
   SHEPHERD_FLUTE_ISSUER=workbench \
   SHEPHERD_FLUTE_TENANT=acme \
   python -m shepherd.mcp.server --self-check
   ```

   `SHEPHERD_FLUTE_ISSUER` / `SHEPHERD_FLUTE_TENANT` 指向注册时写入的
   `channel="<issuer>:<tenant>"`（缺省 `flute` / `default`）。
   MCP 按 §七 的双映射解析出内核 `uid`，校验牧笛令牌与内核身份 `active`，再以该 uid
   铸短 TTL 凭据代其调用；内核侧权限仍按该 uid 的归属绑定与项目授权判定。之后经 MCP
   工具（如 `whoami`、`claim_task`）发起的业务调用，使用的就是解析出的内核身份。

## 九、怎么验证

定向用例：`tests/test_agent_enrollment.py`（有效断言建身份+映射；重复 / 并发同一 uid；
坏签名 / 过期 / 未知 issuer / 租户不匹配 / TTL 过长 / 形状非法 / 重放；请求体身份字段；
disabled / 非 agent / revoked 映射；handle 冲突无孤儿；bootstrap 凭据 aud/label/owner/
revision/TTL；普通 `mint_key` 未绑定仍拒；未配置密钥 503）。

#93b 定向用例：`tests/test_agent_exchange.py`（enrollment → 申请 POST / GET（bootstrap）
→ confirm → exchange 短票；bootstrap 兑换后消费；普通票仅 revision 匹配可换；bootstrap
调业务端点 / grants / confirm / 绑定读出 ⇒ audience_mismatch；撤销回收 enrollment
bootstrap（API 与 CLI admin）且旧 bootstrap 不能再兑换；改授权后旧票 `authz_stale`；
无授权业务调用 `grant_missing`；disabled 身份拒绝；portal exchange 仍只允许 human；
并发兑换只有一个赢家、不产生额外身份/权限）。

MCP 解析定向用例：`tests/test_mcp.py`（新映射经牧笛 uid / handle 路径解析；旧映射不
回归；双映射同 uid 通过、指向不同 uid 显式报错；反向歧义显式报错；revoked / disabled
拒绝；未映射错误文案指向自助注册并保留 `bind-flute` 兜底；部署配置选择渠道；解析不
新增表 / 列；`_flute_url()` 走统一 resolver）。
