# 智能体归属绑定

> 面向读者：改身份层、签发凭据、做门户权限页的贡献者 · 前置阅读：[统一身份](unified-uid.md)、[账号身份](account-identity.md)、[接入与成员](access-and-membership.md)
>
> 状态：**P0（数据与领域层）、P1a/P1b（凭据派生 + 运行时 gate）、P1c（运维 CLI）、P2a（申请 / 查询 / 确认 / 拒绝五个端点）、P2b（撤销 + owner 反查）、P3（写路径条件更新 + 快照边界）已实现**。**0.9.1 增补（[ADR-A112](../adr/ADR-A112-provisioning-agent-identity-http.md)）**：owner HTTP 开通 / key 铸造 / 无旧 key 重置（§6.5）与 B1 `credential_revision` 两轴（§2 / §3）。**P4（门户）不在内核交付范围**：通用 Web 只服务个人，多人协作由集成方基于 API 自建（见 ADR 2026-12-12）。本文只描述已落地的那一层。

一句话定位：**「这个智能体归谁」是一条有状态的绑定关系，不是凭据上的一个字段** —— 人在自己的身份下确认，之后撤销 / 换绑 / 改授权都留痕，旧凭据按版本线自然失效。

---

## 一、为什么单独建表

在此之前，归属只存在于 `agent_keys.owner_uid`（`src/shepherd/flow/credentials.py::mint_key`）。那是**凭据属性**，不是关系：

- 凭据可轮换、可多把，同一主体以「最近登记的那把」为准 ⇒ owner 会漂移；
- 没有任何字段能表达「申请中 / 已拒绝 / 已撤销」；
- 留不下「谁在什么时候同意了这个归属」—— 审计只有凭据签发日志；
- 一个 agent 一个 owner 的唯一约束在凭据表上做不出来。

于是「谁登记了这把钥匙」被当成了「谁同意了这个智能体归我」。本层把归属收成独立表 + 请求状态机 + 追加审计线；**运行时不读它**（那是 P1 的事），所以本层上线不改变任何现有调用的判定结果。

---

## 二、数据模型（`identity.db`）

四张表与既有身份表**同库、同初始化入口**（`src/shepherd/identity_store.py::_ensure_schema` 的语句元组），老库重复执行即自愈。**归属四张表都在 `identity.db`；凭据表 `agent_keys` 仍在 `flow.db`** —— 归属与凭据是**分库**的，跨二者的写（发 key / 重置 key）没有单事务，只能按 fail-safe 顺序编排（§6.5）。

### `agent_ownership` —— 当前事实

| 列 | 类型 | 语义 |
|---|---|---|
| `agent_uid` | TEXT **PK** | 智能体 uid；主键 ⇒ **一个 agent 只有一个 owner** |
| `owner_uid` | TEXT NOT NULL | 绑定的人类 uid |
| `status` | TEXT NOT NULL | `active` / `revoked` |
| `revision` | INTEGER NOT NULL DEFAULT 1 | **归属与授权的 CAS 版本线**（`expected_revision` 的判据），只增不减；0.9.1 起**不再**表达凭据代际（见下行的 `credential_revision`） |
| `credential_revision` | INTEGER NOT NULL DEFAULT 1 | **凭据纪元**（0.9.1 · [ADR-A112](../adr/ADR-A112-provisioning-agent-identity-http.md)）：只有 revoke / 换绑 / owner 重置才 +1；`agent_keys.authz_revision` 与它比较。老库自愈回填 `= revision`，只读缺列按 `revision` 兜底（`Ownership.effective_credential_revision`） |
| `created_at` | TEXT NOT NULL | 行的出生时间（换绑不改） |
| `confirmed_at` | TEXT NOT NULL DEFAULT '' | 最近一次确认时间 |
| `revoked_at` | TEXT NOT NULL DEFAULT '' | 最近一次撤销时间（重新绑定时清空） |
| `updated_at` | TEXT NOT NULL | 最后变更时间 |

索引 `idx_agent_ownership_owner(owner_uid, status)`：**一个人可以有多个 agent**，owner 反查（API / 集成方门户）走它。

### `agent_ownership_requests` —— 请求

| 列 | 类型 | 语义 |
|---|---|---|
| `request_id` | TEXT **PK** | 32 位十六进制 uuid4 |
| `agent_uid` | TEXT NOT NULL | 发起方 |
| `target_owner_uid` | TEXT NOT NULL | 目标 owner —— **只有它本人能确认 / 拒绝** |
| `token_hash` | TEXT NOT NULL | 一次性 claim token 的 `sha256`；**明文只返回一次** |
| `status` | TEXT NOT NULL | `pending` / `confirmed` / `rejected` / `expired` / `cancelled` |
| `revision` | INTEGER NOT NULL DEFAULT 1 | 请求得到结果时的绑定 revision（未决时是 1） |
| `idempotency_key` | TEXT NOT NULL DEFAULT '' | 幂等键；空串 = 不做幂等 |
| `created_at` | TEXT NOT NULL | 创建时间 |
| `expires_at` | TEXT NOT NULL | 过期时刻（缺省 600s） |
| `decided_at` / `decided_by` | TEXT NOT NULL DEFAULT '' | 决定时刻与决定人（过期为 `''`） |

部分唯一索引 `idx_aor_idem(agent_uid, idempotency_key) WHERE idempotency_key <> ''`：同键重复提交只有一行；空键不参与互斥（允许并存，因为「没有键」本身就是「不做幂等」）。索引 `idx_aor_agent(agent_uid, status)` 供「这个 agent 有没有未决请求」类查询。

### `agent_ownership_events` —— 追加审计

| 列 | 类型 | 语义 |
|---|---|---|
| `event_id` | INTEGER PK AUTOINCREMENT | 追加序 |
| `agent_uid` | TEXT NOT NULL | 主体 |
| `owner_uid` | TEXT NOT NULL DEFAULT '' | 请求 / 确认时的目标 owner |
| `action` | TEXT NOT NULL | `request` / `confirm` / `reject` / `expire` / `revoke` / `grant` / `regrant` / `provision`（0.9.1 · owner HTTP 开通，[ADR-A112](../adr/ADR-A112-provisioning-agent-identity-http.md)） |
| `actor_uid` | TEXT NOT NULL | 操作人（惰性过期为 `''`） |
| `actor_kind` | TEXT NOT NULL | `agent` / `human` / `admin`（惰性过期写 `system`） |
| `request_id` | TEXT NOT NULL DEFAULT '' | 关联请求 |
| `revision` | INTEGER NOT NULL DEFAULT 0 | 本次变更后的版本号 |
| `reason` | TEXT NOT NULL DEFAULT '' | 撤销理由 / 授权集合摘要（≤512 字符） |
| `created_at` | TEXT NOT NULL | 事件时刻 |

只 `INSERT`，永不 `UPDATE` / `DELETE`。`reason` 列是对设计初版 DDL 的补充：撤销（owner 或 admin 必须带理由）与授权替换若没有地方落理由，审计就只剩「动作」没有「原因」。

### `agent_permission_grants` —— 授权天花板

| 列 | 类型 | 语义 |
|---|---|---|
| `agent_uid` | TEXT NOT NULL | 主体 |
| `scope` | TEXT NOT NULL | 作用域名（清单见 §四） |
| `acting_as` | TEXT NOT NULL | `self`（以智能体身份）/ `owner`（代表 owner） |
| `granted_by` / `granted_at` | TEXT NOT NULL | 授予人与时刻 |

主键 `(agent_uid, scope, acting_as)`；与归属同库同事务写入。

---

## 三、状态机

```
(none) --request--> pending --confirm--> active --revoke--> revoked
                      |--reject--> rejected
                      |--expire--> expired
revoked --request--> pending --confirm--> active   (rebind，revision 继续递增)
```

- `pending` 的过期是**惰性**判定（读时比较 `expires_at` 与当前时间），不需要定时任务；判定与「置 `expired` + 写事件」在同一事务提交，所以「为什么没成」不会丢。
- **读面也如实报过期（#320）**：`GET /v1/agent-ownership/requests/{id}` 在 `expires_at` 已过且行仍是 `pending` 时投影为 `status: "expired"`（判据就是 `OwnershipRequest.expired()`，与 confirm / reject 的 `request_expired` 同一条）。读面**只派生、不改库**（不写 `expire` 事件、`decided_at` 保持空）——落账仍只发生在 confirm / reject / 重签这类写路径上。消费方不必各自再判一次过期。
- **过期后同 `Idempotency-Key` 再申请 ⇒ 签一条新请求（#320）**：键指向的请求已过期时**不重放**死请求 —— 先把旧请求按惰性语义落成 `expired`（`expire` 事件 `reason` 记 `superseded_by=<新 request_id>`）并让出幂等键（旧行的键加 `#expired-<request_id 前 8 位>` 后缀留痕），再插入一条**新** `request_id` + 新 `expires_at` + 新 `claim_token` 的请求。未过期请求的同键重放语义**不变**（同 `request_id`、`claim_token` 为空串）。
- **owner 侧待确认请求列表（#321）**：`GET /v1/owners/{ownerUid}/ownership-requests` 只读，仅路径上的 owner 本人（与 `GET /v1/owners/{ownerUid}/agents` 同一条可见性判据：非 human ⇒ 403 `kind_not_human`，路径 uid ≠ 凭据 uid ⇒ 403 `owner_uid_mismatch`）。缺省 `status=pending`，支持 `pending|expired|decided|all`（非法值 / 未知参数 / 重复参数 ⇒ 400）；`pending` / `expired` 与 #320 同源按 `effective_status` 派生（读面只派生、不落账），`decided` = confirmed / rejected；排序 `created_at DESC, request_id DESC`。请求投影补 `display_name`（agent 身份账本 `identities.display_name`，查不到给空串，不伪造）；读出仍不含 `token_hash` / claim token。读面**不写库、不创建任何东西**（不建账本、不写 `expire` 事件）。
- `revoked` 之后**必须**重新 request + confirm；不存在「原地换绑」，也不需要（`agent_ownership` 是主键表，换绑只是重新激活同一行）。
- 终态（`rejected` / `expired` / `cancelled`）不可再确认；重复 `confirm` 幂等返回现状，重复 `reject` / `revoke` 同理。

### `revision` 的语义（P1 的判依据）

| 时刻 | `revision` | `credential_revision` |
|---|---|---|
| 首次确认 / `provision`（0.9.1） | `1` | `1` |
| 每次 `set_grants` | `+1` | 不变 |
| 每次 `set_default_authorization`（状态真变） | `+1` | 不变 |
| 每次 `revoke` | `+1` | `+1` |
| 撤销后重新确认（`regrant`，换绑） | `+1` | `+1` |
| owner 手动重置（0.9.1 · `POST .../keys/rotate`） | 不变 | `+1` |
| `backfill_default_grants`（存量回填） | 不变 | 不变 |
| `mint_key`（追加一把 key） | 不变 | 不变 |

**两轴的分工（0.9.1 · [ADR-A112](../adr/ADR-A112-provisioning-agent-identity-http.md)）**：

- `revision` = **归属与授权变更的 CAS 版本**。`expected_revision`（`PUT .../grants` / default-authorization）与条件更新的 `WHERE revision = ?` 都看它；每次归属 / 授权变更都只增不减。
- `credential_revision` = **凭据纪元**，只表达「哪些凭据还有效」。只有**撤销 / 换绑 / owner 变更 / owner 重置**才抬它；授权变更（`set_grants` / `set_default_authorization`）只抬 `revision`，**不再使长期 key 失效**。

凭据记录**签发时**读到的凭据纪元（`agent_keys.authz_revision`）；请求时若 `binding.effective_credential_revision != credential.authz_revision`，即判 `authz_stale`。授权是否放行仍是**每请求 live 读**授权集合 ⇒ 改授权之后旧 key 依然有效，但权限集合立刻是新集合（提权立刻可用、回收立刻拒绝）。因为只增不减，撤销前的旧凭据永远追不上新值 —— 仍不需要全量吊销该 agent 的其他 key。

**老库自愈与兜底**：`IdentityStore._ensure_schema` 在 `agent_ownership` 缺 `credential_revision` 时 `ALTER TABLE ... ADD COLUMN credential_revision INTEGER NOT NULL DEFAULT 0` 并 `UPDATE ... SET credential_revision = revision WHERE credential_revision = 0`（并发 `duplicate column name` 按既有惯例吞掉）；`_ownership_from_row` 读 `SELECT *` 行时缺列 / 0 一律按 `revision` 兜底，只读连接**不 ALTER**（`Ownership.effective_credential_revision = credential_revision or revision`）。已 stale 的 key 不会因回填变成有效。

---

## 四、授权模型

一条授权 = **（做什么，以谁的身份）**：

- `self`：以智能体自己的身份行动，受它自己的项目角色约束；
- `owner`：代表绑定的 owner 行动，受 **owner 的项目角色**约束，并额外加对象过滤。

**最终是否放行 = 绑定有效 ∧ 有对应授权 ∧ 原有 ACL 允许 ∧ 对象过滤通过。** 授权是天花板，不替代项目 ACL。

清单（第一版 17 项 + 0.5.3 开关一项 = 18 项，见 `identity_ownership.GRANTABLE_SCOPES`）：

- self 默认开启（确认时自动写入）：`issue:read`、`issue:write`、`task:read_own`、`task:work`、`project:read`、`file:read`、`file:write`
- self 默认关闭（需显式勾选）：`task:manage`、`version:manage`、`project:write`、`issue:archive`
- owner 组（默认全关）：`issue:read:owner`、`issue:write:owner`、`task:read:owner`、`task:work:owner`、`file:read:owner`、`file:write:owner`
- 开关型（默认关闭 · #395）：`owner:delegate` —— 不是某个动作的授权，而是「`acting_as=owner` 时覆盖 owner 映射表全部非 `None` 项」的那个开关。属于 `owner` 维度，不进 `DEFAULT_SELF_GRANTS`，也永不自动授予
- 永不授予：`ownership:manage`、`credential:issue`、`project:delete`、`member:manage`、任何 `admin:*`（数据层直接拒绝，管理员也绕不过）
- 第一版**不做**：`message:send:owner`、`memory:read:owner`、`memory:write:owner`

两条语义：

- **写隐含读**：持有 `issue:write` 即视为可读 `issue:read`（同资源域，含 `:owner` 变体）。存储仍分开 —— 查 `read` 时也接受同域的 `write`，查 `write` 只认 `write`。
- **作用域自带身份维度**：`:owner` 后缀的作用域只能以 `owner` 身份授予；把 self 作用域标成 `owner` 会被拒绝（否则「以 owner 身份读 issue」就能靠一个 self 授权伪装出来）。开关型 `owner:delegate` 不带后缀但维度同样是 `owner`（`scope_acting_as` 是唯一判据）。

**默认授权开关（#395 · `owner:delegate`）**：

- **是 standing delegation，不是自动冒充**：开关只回答「以 owner 身份行动时授权够不够」，
  身份仍然要每次请求显式声明 `X-Shepherd-Acting-As: owner`；不自动给 owner 身份，也不改
  `claim_identity` 的任务责任语义（两件事、两个开关）。
- **只覆盖 owner 映射表的非 `None` 项**：开着且 `acting_as=owner` ⇒ 视为已覆盖
  `ACTION_OWNER_GRANT_SCOPE` 里全部非 `None` 的作用域（含退回 self 作用域的几项）。
  **永不授予**的动作（显式 `None`）照拒；项目角色与 owner 天花板照旧逐条判。
- **只影响 `owner` 维度**：`acting_as=self` 时行为一个字节不变；`self` 维度永远不因这一行放行。
- **一行表示、可撤销**：打开 = 加一行 `(owner:delegate, owner)`，关闭 = **只**删这一行，
  其余授权原样保留；不进 `DEFAULT_SELF_GRANTS`，也不自动授予。

### 角色 → 所需 self scopes（`SCOPE_MIN_ROLE` 的逆表，#147）

`flow/grant_policy.required_scopes_for_role(role)` 从 `SCOPE_MIN_ROLE` 的 self 组推导
（唯一推导源，不手抄名单）：某档位需要「最低角色 ≤ 该档位」的全部 self 作用域。

| 项目角色 | 所需 self scopes（累计） | 与默认授权的关系 |
|---|---|---|
| `reporter` | `issue:read`, `issue:write`, `project:read`, `file:read` | 默认 7 项的子集 |
| `developer` | 上一档 + `task:read_own`, `task:work`, `file:write` | **= 默认 7 项**（`DEFAULT_SELF_GRANTS`），不产生噪音 |
| `maintainer` | 上一档 + `task:manage`, `version:manage`, `project:write`, `issue:archive` | 额外 4 项是 opt-in |
| `owner` | —（不产出 self 建议） | owner 的能力来自项目角色本身；永不自动授予 |

两条必须记住的语义：

- **scope 是全局的**：授权行挂在 agent 上，不按项目分。提升某项目角色后提示要补的
  scope（如 `task:manage`），补上之后它在**其他项目**同样生效 —— 提示帮你看清「缺哪
  几项」，不是「只在这个项目授予」。反过来，授予前也要想到它对所有项目生效。
- **只提示，绝不自动授予**：`project member add`（CLI）与 `PUT /v1/projects/{projectId}/members/{subjectUid}`
  成功后只回显 `required_scopes` / `missing_scopes` / `permission_hint`（含 `all_held`
  与 `next_step`）；`DEFAULT_SELF_GRANTS` 仍是 7 项不变，补授权必须显式走
  `shepherd ownership grants set --agent <uid> --actor <owner> --grant <scope> ...`
  （**完整替换**：命令里要带上要保留的全部 scope，由 owner 天花板把关）。human /
  非 agent 目标不输出 grants 建议。现有授权读不到时显式报 `grants_status=unavailable`
  且 `missing_scopes=null`（fail closed，不声称 `all held`）。

---

## 五、领域层入口（`src/shepherd/identity_ownership.py`）

| 方法 | 语义 | 关键失败码 |
|---|---|---|
| `request_binding(agent_uid, target_owner_uid, *, idempotency_key, ttl_seconds=600)` | 发起请求，返回 `(request_id, claim_token)`；token 只返回一次。同键重放：未过期的请求返回同一 `request_id` + 空 token；**已过期的请求签一条新请求**（#320：旧请求落 `expired` 并让出幂等键） | `ownership_exists`（已绑定，须先 revoke）、`invalid_target_owner`（自己认领自己）、`invalid_uid`、`invalid_ttl` |
| `confirm(request_id, actor_uid, *, initial_grants=None)` | 目标 owner 本人确认；同事务写 active 绑定 + 默认 self 授权 ∪ `initial_grants` + 事件（`initial_grants` 超出基线的部分由接口层/CLI 先过 owner 天花板） | `request_not_found`、`not_target_owner`、`request_expired`、`already_decided` |
| `reject(request_id, actor_uid)` | 目标 owner 本人拒绝 | 同上 |
| `revoke(agent_uid, actor_uid, actor_kind, *, reason)` | owner 本人或 `admin` 撤销；`revision += 1` 且 `credential_revision += 1`（0.9.1 · ADR-A112：旧 key 全部失效） | `agent_not_bound`、`not_owner`、`invalid_actor_kind` |
| `set_grants(agent_uid, actor_uid, grants, *, expected_revision=None, reason="", actor_kind="human")` | **完整替换**授权集合；集合有变 ⇒ `revision += 1` + 一条 `grant` 事件（**`credential_revision` 不变 ⇒ 长期 key 不失效**，0.9.1 · ADR-A112）；集合一字不差 ⇒ 幂等原样返回；`expected_revision` 与事务内读到的版本不符 ⇒ 整笔回滚 | `agent_not_bound`、`not_owner`、`unknown_scope`、`scope_not_grantable`、`acting_as_mismatch`、`revision_conflict`（含非整数 `expected_revision`，fail closed） |
| `get_binding(agent_uid)` / `list_agents_of(owner_uid, *, include_revoked=False)` | 读事实（任何状态都返回；调用方自己判 `status`） | — |
| `get_request(request_id)` / `list_events(agent_uid)` | 读请求行与审计轨迹 | — |
| `has_grant(agent_uid, scope, acting_as="self", *, imply_write=True)` | **只看授权表**，不判绑定状态 | 未知作用域返回 `False`（不抛错） |

三条不变量：

1. **只有目标 owner 本人能确认 / 拒绝**：判据是 `actor_uid == request.target_owner_uid`，actor 由调用方从凭据解析（P2 的请求体里不接受 `approved_by` 之类的客户端字段）。
2. **token 只落哈希**：库里只有 `sha256`；幂等重放**不重发** token —— 拿不到明文比拿错强。
3. **任何状态变更同时写事件**：状态与事件在同一 `BEGIN IMMEDIATE` 事务里提交。惰性过期这条路径也一样：先置 `expired` 并写 `expire` 事件，**再**把错误抛给调用方（在事务之外抛，否则标记会被回滚）。

换绑（撤销 → 重新确认）会把授权集合**重置**成基线（默认 self 七项 ∪ 本次 `initial_grants`）：不静默继承上一次绑定给出的 owner 组权限。

---

## 六、HTTP 端点与 bootstrap 流程

### 6.1 HTTP 端点（P2a 申请 / 查询 / 确认 / 拒绝 + P2b 撤销 / owner 反查）

P2a 落前五条（申请 / 查询绑定 / 查询请求 / 确认 / 拒绝），P2b 落后两条
（撤销 / owner 反查）。一条一 PR。**0.9.1 另加三行**（`POST /v1/identities`、`POST /v1/agents/{agentUid}/keys`、`POST /v1/agents/{agentUid}/keys/rotate`，见 [§6.5](#65-owner-开通--铸造--重置-key091--adr-a112)）。

| 方法与路径 | 凭据 | 谁能调 | 成功 | 关键失败码 |
|---|---|---|---|---|
| `POST /v1/agents/{agentUid}/ownership-requests` | agent | 该 agent 本人（路径 uid = 凭据 uid） | `202 {request_id, expires_at, claim_token}` | `idempotency_key_required`（400）、`invalid_target_owner`（400/404）、`ownership_exists`（409） |
| `GET /v1/agents/{agentUid}/ownership` | 任何 | agent 本人或当前 owner | `200` 绑定 + 授权集合 | `agent_not_bound`（**404**）、`not_owner`（403）、`forbidden`（403） |
| `GET /v1/agent-ownership/requests/{requestId}` | 任何 | 发起 agent 或 `target_owner_uid` | `200` 请求现状 | `request_not_found`（404）、`not_target_owner`（403） |
| `POST /v1/agent-ownership/requests/{requestId}/confirm` | human | **只有** `target_owner_uid` 本人 | `200` 绑定（`revision=1`、默认 self 七项） | `request_expired`（410）、`already_decided`（409）、`not_target_owner`（403） |
| `POST /v1/agent-ownership/requests/{requestId}/reject` | human | `target_owner_uid` 本人 | `200` 请求现状（`rejected`） | 同上 |
| `DELETE /v1/agents/{agentUid}/ownership` | human | **当前 owner 本人** | `200` 绑定（`status=revoked`、`revision` +1） | `not_owner`（403）、`kind_not_human`（403）、`agent_not_bound`（**404**）、`invalid_argument`（400，请求体形状） |
| `GET /v1/owners/{ownerUid}/agents?include_revoked=` | human | **只有** `ownerUid` 本人（路径 uid = 凭据 uid） | `200 {owner_uid, agents: [OwnershipBinding]}`（空名册是 `200 + []`） | `owner_uid_mismatch`（403）、`kind_not_human`（403）、`invalid_include_revoked`（400） |
| `GET /v1/owners/{ownerUid}/ownership-requests?status=` | human | **只有** `ownerUid` 本人（路径 uid = 凭据 uid） | `200 {owner_uid, requests: [OwnershipRequest]}`（空列表是 `200 + []`） | `owner_uid_mismatch`（403）、`kind_not_human`（403）、`invalid_status`（400） |
| `PUT /v1/agents/{agentUid}/ownership/grants` | human | **当前 owner 本人** | `200` 绑定 + 新授权集合（`revision` +1；同一集合 ⇒ 幂等不抬） | `not_owner`（403）、`kind_not_human`（403）、`agent_not_bound`（**404**）、`expected_revision_required`（400）、`revision_conflict`（409）、`grant_exceeds_owner`（403） |
| `PUT /v1/agents/{agentUid}/ownership/default-authorization` | human | **当前 owner 本人** | `200` 绑定 + 新授权集合（`revision` +1；状态不变 ⇒ 幂等不抬）；body `{"enabled": bool}` | `not_owner`（403）、`kind_not_human`（403）、`agent_not_bound`（**404**）、`invalid_argument`（400，`enabled_required` / `enabled_not_bool` / `unknown_body_field`）、`grant_exceeds_owner`（403） |
| `PATCH /v1/identities/{uid}` | 任何已登录 | 本人（`uid == subject.uid`）或 active agent 的人工 owner（#386） | `200` 与 `GET /v1/identities/{uid}` 同形状的最新身份投影（含 `nickname` / `display_name`） | `identity_not_found`（404）、`forbidden`（403，`details.reason=identity_nickname_forbidden`）、`invalid_argument`（400） |

P2b 两条的可见性与语义：

- **身份读面的 owner 投影（#377 · D2）**：owner 是责任关系，不是隐私关系 ——
  `GET /v1/identities/{uid}` 与 `POST /v1/identities/resolve` 对所有**已登录**调用者
  返回 `owner_uid` 与 `owner_display_name`（owner 的 `identities.display_name`），
  不按项目或调用者裁剪。
  - 只有 `kind == "agent"` 且 `agent_ownership` 为 **active** 才有值；revoked /
    unbound / 不存在 / 人类 / app ⇒ 两个字段都是空串（响应形状始终带这两个字段，
    含 `exists:false` 最小投影）。
  - **owner 昵称（#397）**：同一投影还恒带 `owner_nickname`（owner 的
    `identities.nickname`），与 `owner_display_name` 同一行、同一次查询取回
    （`identity_ownership.identity_names_of`，每批一条 `SELECT`，不按 agent / owner
    数量增加查询）。取值条件与 `owner_display_name` 逐字相同，其余空串（含老库缺
    `nickname` 列：按空串读，不建列、不 ALTER）。`owner_display_name` 语义不变；
    客户端 owner 标签展示顺序 `owner_nickname` → `owner_display_name`。
  - 数据源是 active `agent_ownership`（只读 helper），**不回退**到 legacy
    `agent_keys.owner_uid` 自述；读面只读、不建库、不建身份。
  - 批量解析 `POST /v1/identities/resolve`：请求体只认 `{"uids": [...]}`（非空数组、
    最多 200 项、每项非空字符串，非法输入 400）；重复 uid 去重并保留首次出现顺序；
    响应 `{"identities": [...]}` 与去重后顺序逐项对齐，每项与 detail 同形状。
    只读路由，不走写侧审批 / 幂等。
  - 边界：本决定只打开 **owner 归属读面**。归属申请明细、`grants`、撤销 / 授权管理的
    既有 owner-only 权限不变（见上表 `GET /v1/agents/{agentUid}/ownership`、
    `GET /v1/owners/{ownerUid}/agents`）。
- **身份昵称（#386 · `PATCH /v1/identities/{uid}`）**：用户自选展示名写路径，写身份
  账本 `identities.nickname`（不经过 `flow/commands.py`，在 `_OWNERSHIP_WRITE_HANDLERS`
  登记表里，按归属类写操作既有规范）。`display_name` 仍是 IdP / enrollment 真源，
  **本接口不改写它**，也不碰 `handle` / `kind` / `status` / 归属关系。判据：
  - 鉴权：已登录主体 `uid == {uid}`（本人）**或** 目标是 agent 且主体是 `human` 且
    `agent_ownership` 为 active 且 `owner_uid == subject.uid`；其余 403 `forbidden`
    （`details.reason=identity_nickname_forbidden`）。
  - 校验：请求体只认 `{"nickname": "<str>"}`（未知字段 400 `unknown_body_field`）；
    trim；≤80 字符；不得含控制字符 / 换行；不得等于 uid；`""` 表示清除。失败一律
    400 `invalid_argument`（`details.reason` 固定：`nickname_required` /
    `nickname_not_string` / `nickname_too_long` / `nickname_control_char` /
    `nickname_equals_uid`）。
  - 目标不在账本里（含 uid 形状不合格 / 账本缺失）⇒ 404 `identity_not_found`，
    **不创建身份、不建库、不建表**。
  - 读面（`GET` / `resolve`）每项恒带 `nickname`（`exists:false` 最小投影给空串）；
    展示优先 `nickname`，为空回落 `display_name`。老库缺列时只读路由不 ALTER，按空串
    兜底；写路由经 `IdentityStore._ensure_schema` 幂等补列后写入。
  - 审计边界：身份账本没有通用事件表，本轮不新增、不伪造审计记录；拒绝仍走既有
    API 侧鉴权 / 错误信封。
- **撤销**：`status` 置 `revoked` 且 `revision += 1`，撤销前的旧凭据在下一次业务请求
  即被 `binding_revoked` 拦住（不需要逐一吊销 key）；重新启用走完整的
  `request` → `confirm`（换绑重置授权集合）。请求体**可选**，只认 `reason`
  （字符串、空串合法），出现别的字段 ⇒ 400 `unknown_body_field`。
  重复撤销是**幂等**的（200、`revision` 不变、不写第二条 revoke 事件）。
  🔴 **HTTP 不开放 admin 撤销**：API 目前没有 admin 凭据种类，管理员撤销继续走 CLI
  （`shepherd ownership revoke --admin`）—— 不为一个端点凭空造一种身份。
- **owner 反查**：只读**自己**的名册，路径 `ownerUid` 与凭据 uid 逐字相等才认
  （否则 403 `owner_uid_mismatch`，不是「空结果」——否则它就成了一个探测面）。
  缺省只列 `active`，`include_revoked=true` 才把 `revoked` 一起带回来；参数只认
  `true` / `false`（大小写不敏感），其他值 ⇒ 400 `invalid_include_revoked`。
  排序沿用领域层 `created_at, agent_uid`，每项复用 `OwnershipBinding`，
  **不含** claim token / `token_hash` / 请求材料。
- **owner 侧请求列表（#321）**：`GET /v1/owners/{ownerUid}/ownership-requests`
  与 owner 反查同一条可见性判据（只读自己的：路径 uid = 凭据 uid、`kind == human`）。
  缺省 `status=pending`，`status` 只认 `pending|expired|decided|all`（非法值 / 未知参数 /
  重复参数 ⇒ 400）；`pending` / `expired` 与 #320 同源按 `effective_status` 派生
  （读面只派生、不落账），`decided` = confirmed / rejected，`all` 不过滤。
  排序 `created_at DESC, request_id DESC`，每项复用 `OwnershipRequest`，
  **不含** claim token / `token_hash`。读面不写库、不创建账本。

P5b 一条的语义（owner 自管授权）：

- **完整替换（PUT）**：请求里的 `grants` 就是替换后的**全部**内容；空数组 `[]` 合法
  （= 清空）。不做增量、不做合并 —— 增量在并发下会退化成「谁最后写谁赢」的盲写。
- **`expected_revision` 必填**：缺或不是整数 ⇒ 400 `expected_revision_required`
  （改请求即可）；与现状不符 ⇒ 409 `revision_conflict`（重读绑定再试）。两个码**不合并**：
  合并后客户端不知道该改参数还是该重读。版本检查先于幂等分支：版本对不上时哪怕集合
  一字不差也 409（调用方读到的世界已经过期）。
- **幂等**：同一集合重复发 ⇒ 200、`revision` 不变、不写第二条 `grant` 事件。比较口径是
  `(scope, acting_as)` 集合（顺序/重复项不影响判定）。
- **owner 天花板**：只能授出自己项目角色够格的作用域，判据在 `flow/grant_ceiling.py`
  （读 `project_members`）：双方都有**有效**成员行的项目才算共享项目；角色取「任一共享
  项目里够格」；没有共享项目时只允许 `DEFAULT_SELF_GRANTS` 基线。越权 ⇒ 403
  `grant_exceeds_owner`，`details.scope` 指出是哪一项。
- **CLI 不是绕过口**：`shepherd ownership grants set` 与 HTTP 共用同一套天花板判据
  （清空必须显式 `--clear`，否则「什么也没给」与「刻意清空」在命令行上长得一样）。
- 🔴 **不开放管理员改授权**：API 没有 admin 凭据种类，管理员通道只有 CLI；请求体里出现
  `actor_uid` / `owner_uid` / `admin` 之类字段即 400 `unknown_body_field`。
- 改授权 = 抬 `revision`（**不抬 `credential_revision`**）⇒ 长期 key **继续有效**，
  授权集合每请求 live 读 ⇒ 提权立即生效、回收立即拒绝（0.9.1 · [ADR-A112](../adr/ADR-A112-provisioning-agent-identity-http.md)）。使旧 key 失效的是 `credential_revision`：**revoke / 换绑 / owner 变更 / owner 手动重置** 才抬它（旧语义「改授权抬 revision ⇒ 旧 key `authz_stale`」已作废）。

默认授权开关一条的语义（#395 · `PUT /v1/agents/{agentUid}/ownership/default-authorization`）：

- **只动一行**：`enabled=true` 加 `(owner:delegate, owner)`、`enabled=false` **只**删这一行；
  其余授权（默认 self 七项、已有 `:owner` 变体）原样保留。不复制、不清理逐项授权。
- **判据链与 `PUT grants` 同一套**（每步独立报错）：`kind != human` ⇒ 403
  `kind_not_human`；body 白名单只认必填布尔 `enabled`（缺 ⇒ 400 `enabled_required`；
  不是布尔，含 `0`/`1` ⇒ 400 `enabled_not_bool`；多字段 ⇒ 400 `unknown_body_field`）；
  路径 agent 无 active 绑定 ⇒ 404 `agent_not_bound`；不是本人 ⇒ 403 `not_owner`；
  owner 天花板（`owner:delegate` 也要过，见 `SCOPE_MIN_ROLE`）⇒ 403
  `grant_exceeds_owner` + `details.scope`。
- **幂等**：开关已是目标状态 ⇒ 200、`revision` 不变、不写事件。状态真变了 ⇒
  `revision += 1` + 一条 `grant` 事件（`actor` = 本次 owner，`reason` 带
  `default_authorization=enabled|disabled`）；`credential_revision` 不变 ⇒ 长期 key 不失效（0.9.1 · ADR-A112）。
- **不另造返回形状**：成功 200 与 `GET /v1/agents/{agentUid}/ownership` 同投影
  （`OwnershipBinding`），其中 `default_authorization_enabled` 即开关当前状态 —— 它就是
  `grants` 里有没有那一行，不另存一列。
- **`GET` 读面同步露出** `default_authorization_enabled`（同一个 `_binding_payload`）。

三条贯穿全组的纪律：

- **身份一律来自 bearer 凭据**，请求体不参与身份判定：`approved_by` / `owner_uid` /
  `actor_uid` 之类字段出现即 400 `invalid_argument`（`details.reason=unknown_body_field`）。
  「谁能确认」这件事由 `actor_uid == request.target_owner_uid` 判定，领域层再判一次。
- **claim token 只出现一次**：`request` 的 202 里有明文，库里只有 `sha256`；
  同 `Idempotency-Key` 重放 ⇒ 同 `request_id` 且 `claim_token=""`。任何读出口
  都不回显 `token_hash`。请求投影的 `display_name`（#321）取自 agent 身份账本的
  `identities.display_name`；查不到 ⇒ 空串（不伪造）。
- **`agent_not_bound` 在这两个读端点上对外是 404**（请求的绑定确实不存在），
  而**不是** P1b gate 那档 403。两处口径并存是刻意的：P1b 说的是「你在某个业务动作上
  被归属拦住」，这里是「你读的这条资源不存在」。除这三个端点外，其余一切仍是 403。

### 6.2 bootstrap 例外只开在「申请」这一个端点

P1b 的 `subjects.verified_subject()` 对**没有绑定**的 agent 返回 `agent_not_bound`，
所以未绑定的 agent 连申请端点都进不来 —— 「先有绑定才能申请绑定」是个死锁。P2a 的解法
是把归属级做成**可选开关**，且只在一处关掉：

- `subjects.verified_subject(..., check_ownership: bool = True)`：缺省 `True`，现有
  行为逐字不变；`False` 时**不评估**归属级（不进 `checks`，`verified` 仍要求
  「评估过的全通过」—— 跳过不等于通过）。
- `api/auth.py::authenticate(..., check_ownership: bool = True)` 透传；
- 路由表里**只有** `POST /v1/agents/{agentUid}/ownership-requests` 标了
  `check_ownership=False`（`RouteSpec` 的字段，测试直接断言这张表）。

关掉归属级**不关**的四条判据：凭据有效、账号 active、`kind == "agent"`、
路径 uid 与凭据 uid 逐字相等。它们不在 gate 里就在 handler 里，一条都没放宽。
其余六个端点（GET 绑定 / GET 请求 / confirm / reject / **DELETE 撤销** /
**GET owner 反查**）一律走完整六级 gate —— 撤销改的是一条**已存在**的绑定，
反查读的是**自己**的名册，两者都没有 bootstrap 例外可讲。

**P2 不放开发凭据的 gate**：申请端点只让「已有凭据、尚未绑定」的 agent 发起申请，
它不铸凭据。第一把凭据仍按下面 6.4 的顺序（CLI request → confirm → mint）产生 ——
把 mint 也开放给 HTTP，等于让「任意持票主体」能给自己造出一个受信任身份，
这不是归属端点该管的事。

> 🔁 **0.9.1 起本节的「HTTP 不开放 mint」已被 [ADR-A112](../adr/ADR-A112-provisioning-agent-identity-http.md) 取代**（新增 owner 开通 / 铸造 / 无旧 key 重置三个 HTTP 端点，见 §6.5）。本节与 §6.4 的流程描述**原样保留**，作为「旧的邀请码 / enrollment 入口」口径：`request → confirm → mint`、bootstrap 例外只开在申请端点、enrollment bootstrap 都仍然有效、判定一行未改。现行的两个入口：owner 直接开通（§6.5，主动建新 agent）与邀请码 / enrollment（§6.4，既有 agent 自助申请）。

### 6.3 运维 CLI（排障与离线入口，P2a 之后仍保留）

P2a 上线后，运维 CLI（`shepherd ownership`，`src/shepherd/cli.py`）仍然有用
（排障、批量盘点、离线环境），但不再是唯一入口：申请 / 确认 / 拒绝 / 撤销 / 反查
也可以走 HTTP（凭据得先有 —— 见 6.2 的例外说明）。**管理员撤销只有 CLI 一条路**
（`revoke --admin`）：HTTP 侧没有 admin 凭据种类，P2b 不为一个端点凭空造一种身份。
CLI **只做转接**：解析参数 → 调领域层 → 上屏，不写一行 SQL、不自己判状态机。

| 命令 | 语义 | 退出码 |
|---|---|---|
| `request --agent A --owner O [--ttl 900] [--idempotency-key K]` | 发起请求；打印 `request_id` + **一次性 claim token** + `expires_at` | 0 / 2（`ownership_exists`、`invalid_target_owner`…） |
| `confirm --request R --actor O [--grant SCOPE ...]` | 目标 owner 本人确认；打印 agent / owner / revision / 授权集合 | 0 / 2（`not_target_owner`、`request_expired`、`already_decided`） |
| `revoke --agent A --actor O [--admin] [--reason TEXT]` | owner 本人（`--admin` 时以管理员身份）撤销；`revision += 1` | 0（含幂等）/ 2（`agent_not_bound`、`not_owner`） |
| `show --agent A` / `list --owner O [--include-revoked]` | 只读查询 | 0；无绑定时 `show` 退出码 1 + `agent_not_bound` |
| `reconcile [--dry-run]` | 只读盘点存量凭据（见 §八「存量数据的 reconcile」） | 0（含「有发现」）/ 1（库不可读） |
| `import-agents [--profiles-dir PATH]` | 导入存量 agent profiles 身份（幂等，显式写命令） | 0 / 1（身份账本错误） |
| `migrate-member-aliases [--apply] --by HUMAN [--flow-db PATH] [--identity-db PATH]` | 迁移 `project_members` 旧 profile 名别名（缺省 dry-run） | 0 / 1（库不可读）/ 2（apply 的 `--by` 非 active human） |

三条上屏契约：

- **claim token 只出现一次**：首次 `request` 的输出里有它，库里只有 `sha256`；
  同 `--idempotency-key` 重放时 CLI 明写「token 不再回显，用原 request_id」——
  拿不到明文比拿错强（与领域层同一裁定）。
- **失败只走稳定 code**：领域错误一律 `Error: [code] message` 打到 stderr，
  `--json` 之类的人类可读包装不在这一层做（脚本按 code 分支）。
- **只读命令不建库**：`show` / `list` / `reconcile` 打开的是**已存在**的账本
  （`mode=rw`，缺文件即 `None`），账本不存在时按 `agent_not_bound` / 空结果收口，
  不留下一个空 `identity.db`；`reconcile` 跑完两个库一个字节都不变。

### 6.4 从 0 到有 key：新 agent 的完整 bootstrap

新 agent **没有**凭据（所以也没有身份可解析），签发的顺序是「先建立关系、再铸凭据」，
不能反过来：

1. **登记主体**（身份账本）：`identities.kind='agent'` 的那一行必须先存在
   （`IdentityStore.create_identity("agent", uid=...)`）。依据：签发 gate 靠
   `subject_facts()` 判「这是不是智能体」，查不到 kind 的主体走的是人类 / app 的
   原路径 —— 也就是说，**账本里没有这一行，归属 gate 根本不生效**。
2. **发起请求**（agent 或 owner / 管理员代发）：
   ```bash
   shepherd ownership request --agent <agent_uid> --owner <owner_uid> --idempotency-key <k>
   ```
   输出里的 `claim_token` 只此一次，交给目标 owner。
3. **目标 owner 本人确认**（actor 必须是请求里的 `target_owner_uid`，别人确认一律
   `not_target_owner`）：
   ```bash
   shepherd ownership confirm --request <request_id> --actor <owner_uid> [--grant issue:write:owner]
   ```
   同一事务里落 active 绑定（`revision=1`）+ 授权集合（默认 self 七项 ∪ `--grant`）+ 审计事件。
   P2a 起同样的动作也可以走 `POST /v1/agent-ownership/requests/{requestId}/confirm`。
4. **铸凭据**：`flow/credentials.py::mint_key()` 此时才放行 —— `owner_uid` 与
   `authz_revision` 从绑定**派生**（不再接受调用方自述 owner）。当前没有 mint 的 CLI
   入口，由宿主进程 / 部署脚本调用。🔴 **P2 不提供 mint 端点**：归属端点管的是
   「关系」，不是「发证」；申请端点关归属级只为解开死锁，签发 gate 一行未动。
   > 🔁 **0.9.1 起本条已被 [ADR-A112](../adr/ADR-A112-provisioning-agent-identity-http.md) 取代**：owner 可以通过 HTTP 铸造（`POST /v1/agents/{agentUid}/keys`）与无旧 key 重置（`.../keys/rotate`），**第一把凭据不再只能靠 CLI**；上面 1–4 步仍然是邀请码 / enrollment 入口的现行流程（不变），不是唯一入口。两入口并存见 §6.5。
5. **验收**：`shepherd ownership show --agent <agent_uid>` 看得到 `status=active`、
   `revision=1` 与授权集合；随便调一个受保护命令，401 / 403 应为 `0` 且不再出现
   `agent_not_bound`。

反过来（**退役 / 转手**）：`revoke` → 重新 `request` + `confirm`（`revision += 1`）→
**重新铸凭据**。撤销不会吊销已有的 key，它们在下一次请求时以 `authz_stale` 被拒
（见 §八）。

### 6.5 owner 开通 / 铸造 / 重置 key（0.9.1 · [ADR-A112](../adr/ADR-A112-provisioning-agent-identity-http.md)）

这三个端点是「人类 owner 的工作台入口」：主动建一个 agent、给它发 key、丢了 key 再把它
救回来。**不需要预置身份、不需要邀请码、不需要旧 key**。判据顺序与 `PUT .../grants`
同款（`who.kind != "human"` 或人类带 `agent:<uid>` 代理身份 ⇒ 403 `kind_not_human` →
请求体白名单 ⇒ 400 → 无 active 绑定 ⇒ 404 `agent_not_bound` → 非 owner ⇒ 403
`not_owner` → 目标 disabled ⇒ 403 `account_disabled` → 服务层）。

| 方法与路径 | 凭据 | 谁能调 | 成功 | 关键失败码 |
|---|---|---|---|---|
| `POST /v1/identities` | human | active human 本人 | `201` `IdentityProjection`（与 `GET /v1/identities/{uid}` 同形状；无 key 明文） | `kind_not_human`（403，agent / app / 代理身份）、`invalid_argument`（400，`kind_required` / `kind_not_string` / `kind_must_be_agent` / `display_name_*` / `framework_*` / `unknown_body_field`） |
| `POST /v1/agents/{agentUid}/keys` | human | **当前 active owner 本人** | `201 {key, expires_at_ms: null}`（追加一把，不撤销已有 key；`Cache-Control: no-store`） | `not_owner`（403）、`kind_not_human`（403）、`agent_not_bound`（**404**）、`account_disabled`（403）、`invalid_argument`（400，`label_not_string` / `label_too_long` / `unknown_body_field`） |
| `POST /v1/agents/{agentUid}/keys/rotate` | human | **当前 active owner 本人** | `200 {key, expires_at_ms: null}`（**lost-key reset**，不需要旧 key） | 同上（顺序与码完全相同） |

- **owner 丢失 key 重置（lost-key reset）**：`POST .../keys/rotate` 是「忘记密码」的
  入口 —— **先抬凭据纪元、再作废旧 key、铸一把新的**。uid 不变、归属不变、授权集合不变、
  `revision` 不变；`credential_revision += 1`；该 agent 名下**全部** active 凭据（长期
  key、enrollment bootstrap、换票短票，不区分 `aud` / `label`）置 `revoked`，随后铸一把
  `aud` 取自服务端配置、`ttl_seconds=None` 的新 key。当前一把 active key 都没有时仍成功
  （撤销 0 行，照样铸新 key）⇒ **反复重试始终能恢复，不会锁死**。明文只在本次响应里
  （`Cache-Control: no-store`；不写日志 / 事件 / 审计，只落 `key_hash`）。
- **跨库顺序（fail-safe，无分布式事务）**：归属表在 `identity.db`、`agent_keys` 在
  `flow.db`。步骤 1：`identity.db` 单事务内校验 active 绑定 + owner 仍是本人，`credential_revision = effective + 1`，CAS `WHERE agent_uid=? AND status='active' AND credential_revision=?` 命中 1 行，提交（`OwnershipStore.rotate_credential_revision`，**不写归属事件、不动 `revision` 与 grants**）。步骤 2：`flow.db` 一个 `BEGIN IMMEDIATE` 事务里 `credentials.revoke_agent_keys(conn, uid)` + `mint_key(..., owner_uid=本人, ttl_seconds=None)` + 提交（`identity_provisioning.rotate_agent_key`）。任一步失败或响应丢失 ⇒ **旧 key 已不可用**（纪元已抬或行已撤销），owner 再调一次即可恢复；不会留下「失败后旧 key 还能用」的状态。`flow.db` 打不开 / 不可写 ⇒ 500 `flow_db_unavailable`（与 `POST /v1/auth/agent-exchange` 同一映射，**不建库**）。
- **请求体白名单只有 `label`**（可选字符串，trim 后 ≤128）：`ttl_seconds` / `owner_uid` / `aud` / `expires_at_ms` / `key` / `token` / `old_key` 一律 400 `unknown_body_field` —— 有效期恒「不过期」、受众由服务端给、owner 只来自凭据、重置端点不需要旧 key 材料。
- **身份保留**：重置只换钥匙，不换身份 —— `agent_ownership.owner_uid` / `revision` / 授权集合、`identities` 行、`agent_ownership_events` 都不动；agent 记在项目成员 / 任务 / Issue 上的引用全部照旧，只是旧 key 下一次请求即被拒（`key_revoked` 或 `authz_stale`，fail closed）。
- **不改旧链路**：邀请码 / enrollment（`POST /v1/agent-enrollments`）/ `request → confirm` / bootstrap exchange 判定一行不改；`credentials.rotate_key(old_token)`（已知旧 key 时旋那一把的 CLI 语义）保持不动，本端点不调用它。`POST /v1/identities` 只建 kernel-native 身份（不自动建 Flute 绑定 / `account_bindings` / profile）。
- **非幂等与无上限**：三个端点都没有 `Idempotency-Key`（重复提交会建出多个 agent / 多把 key，并发 rotate 最后写入者生效）；不设 owner 级 agent 数量上限，也不设每 agent key 数量上限。
- **部署前提**：这三个端点写 `identity.db` 与 `flow.db` ⇒ 默认只读的 `api-render` 部署用不了，需要可写部署（`--writable`，见 [api-deploy.md](../api-deploy.md) §4.2）。

---

## 七、本层不做什么

- ~~不改运行时判定~~：**#28 P1b 已接入**、**#51 P5a 再接入授权级**，`subjects.verified_subject` 从四级变六级（见下一节）；
- ~~不动凭据~~：**#28 P1a/P1b 已接入** —— `agent_keys` 增加 `authz_revision`，`mint_key()` 对智能体从绑定派生 owner / 凭据纪元（不再接受自述），`subjects.verified_subject` 第三级按凭据纪元判定；人类 / app 路径一行未改；**0.9.1 起凭据纪元 = `agent_ownership.credential_revision`**（[ADR-A112](../adr/ADR-A112-provisioning-agent-identity-http.md)：授权变更不再使 key 失效，只有 revoke / 换绑 / owner 重置才抬纪元）；
- ~~不提供 HTTP~~：**#28 P2a 已接入 5 个端点、P2b 已接入撤销与 owner 反查 2 个端点**（见 §6.1）；HTTP 层不写一条 SQL —— 七条路由全部走 `identity_ownership.OwnershipStore`（撤销与反查也一样）。**0.9.1 另接入 3 个 owner 开通 / key 端点**（§6.5：`POST /v1/identities`、`POST /v1/agents/{agentUid}/keys`、`.../keys/rotate`），跨库编排在 `identity_provisioning`，handler 同样不写 SQL；
- **不实现并发条件更新**：写方法已在 `BEGIN IMMEDIATE` 里，但「撤销与确认竞争」的显式用例与 `WHERE revision = ...` 的全面收紧属 P3；
- **不碰 `identities` / `account_bindings`**：身份账本与渠道绑定维持原语义 —— 归属是**人与人之间的关系**，不是渠道绑定。
- **不消费身份链接（0.8.0 · #405）**：显式身份链 `identity_links`（[审批人规范身份](approval-identity.md)）只影响**审批归属解析**与**同人比较**；本层的 `owner_uid`、`authz_revision`、授权集合与 `acting_as=owner` 一律按 uid 字面判定，**不跟随链接**。`agent_ownership.owner_uid` 是链接的 alias 时不会自动改写 —— 归属变更仍走显式 `ownership request → confirm`。

已知限制：

- 撤销**不同步**到已导出的快照（P3 文档要写清导入方必须重新校验）；
- 授权是资源域级，没有单条 issue / 单个任务的 ACL；
- 「在途请求不中断」：已进入执行的调用跑完，下一次调用才按新 revision 判定。

---

## 八、运行时判定：核验链从五级变六级（#28 P1b + #51 P5a）

```
authenticated → account_active → ownership → grant → project_authorized → task_responsible
```

`ownership` 是第三级（`flow/subjects.py::_check_ownership`），`grant` 是第四级
（`_check_grant`），**两级都只对 `kind=agent` 生效**：
归属是 agent→human 的关系，人类 / app 主体直接通过（把人类卷进来只会凭空多一个
失败点，而没有任何安全收益）。

判定顺序与各自的稳定码（每一步都是**独立**的拒绝理由，不合并成一个「无权」）：

1. **没有可用的绑定** ⇒ `agent_not_bound`。例外：`authz_revision == 0` 且凭据 `owner_uid`
   非空 ⇒ **legacy 放行**（标记 `legacy_unbound` + 每 uid 每小时一条 warning）。
   「账本不存在 / 读不到」「账本在、但没有 `agent_ownership` 表」都归本档 —— 与领域层
   `identity_ownership.binding_of()` 的契约一致（`None` = 没有可用的归属事实，调用方
   一律 fail closed，**不得**当成放行）。本层刻意不发明「读不到账本 = 503」的第二档：
   五个码全是 403，客户端按 `code` 决定下一步；从未建过 `identity.db` 的部署里，
   存量凭据也照样不走这次升级而失效。
2. **绑定不是 active** ⇒ `binding_revoked`（「还没申请」与「被收回过」分开报，
   处理动作不同：一个去申请，一个先谈清楚再重新确认）。
3. **版本不相等** ⇒ `authz_stale`（`credential.authz_revision != binding.effective_credential_revision`；0.9.1 起比的是凭据纪元，不是 `revision`）。
   先比版本再比 owner：版本不对说明这把 key 是旧凭据纪元下签的（撤销 / 换绑 / owner 重置之后），owner 也可能已经换人 ——
   先让人重铸，比先扣一顶 `owner_mismatch` 的帽子准确。
4. **绑定 owner ≠ 凭据 owner** ⇒ `owner_mismatch`。
   🔴 **不静默改成绑定的 owner**：那就是「凭据属性的 owner 漂移」这个老毛病。
5. **owner 主体不存在 / 已停用** ⇒ `owner_inactive`（归属链断了）。

`agent_not_bound` / `binding_revoked` / `authz_stale` / `owner_mismatch` /
`owner_inactive` 五个码在 API 层**统一映射 403**（`api/errors.py::ownership_denied`）：
调用方身份已确定，拒的是「归属」，不是「你是谁」—— 401 会让客户端去重复认证，
404 则藏在「项目不可见」后面，两者都指错方向。命令层的同一套码走
`api/app.py::_command_error`（**不在这里登记就会落进 `unmapped_command_code`→500**），
`flow/commands.py::_HTTP_STATUS` 与接口层同口径（CLI 也读它）。

### 凭据构造：单一入口（#74）

构造 `subjects.Credential` 的字段拼装收在 `flow/subjects.py` 一处，避免 HTTP 与
工具层两条路径漂移：

- `build_credential(uid, *, owner_uid, authz_revision, ...)` —— 共享构造/补全函数；
  API（`api/auth.py::resolve_credential` 从 `CredentialRecord` 传 uid / owner_uid /
  authz_revision）与工具层都走它。token 记录路径**不**解析 profile。
- `profile_binding_facts(profile_id)` / `credential_for_profile(profile_id)` —— 工具层
  专用：`uid` 通过 `identity.authz_uid(profile)` 解析（`agent.json` / `SHEPHERD_AGENT_UID`
  的 uid；没有 `agent.json` 时把 `deployment.flute.agent_id` 按身份账本只读解析成 uid，
  见 `docs/design/account-identity.md` §七.1），`owner_uid` / `authz_revision`
  取自 `identity_ownership.binding_of(uid)`；无绑定 ⇒ 空 / 0（调用方按 fail closed
  判 `agent_not_bound`）。存量回落串 `shepherd:<profile>` **不**当 uid 参与鉴权（查不到
  绑定即返回空 uid）。`_create_caller()` 的 profile 名只作审计字符串，不再当 uid。
- 工具层 `issue` 的 `assign` / `update` 因此与 HTTP 同一条构造口径：同一 agent
  在两边得到等价的 `Credential`（active 绑定通过；legacy 无绑定但有 `owner_uid`、
  `authz_revision=0` 仍放行；无绑定且无 `owner_uid` 仍 `agent_not_bound`）。
  身份不可得时两条动作共用 `tools/issue.py::_resolve_caller` fail closed：`error`
  仍是 `caller_unknown`（兼容旧调用方），另带结构化 `reason`（`caller_profile_missing`
  / `identity_unresolved`）、`next_action`，解析失败时还有 `profile` / `detail`
  （只含 `resolve_identity` 的 status/detail，不含凭据材料）。standalone 无 Flute
  的部署见 [account-identity.md §七.1](account-identity.md#七客户端)。

### 第四级 · 授权（grant，#51 P5a）

判的是「这次动作要的作用域，这个智能体有没有」—— 授权是**天花板**，不是 ACL 的替代
品：这一级给的是「能不能做这类事」，项目成员与角色仍由下一级判定。

两张**静态**映射收在 `flow/grant_policy.py`，它们是唯一真源：

- `ACTION_GRANT_SCOPE`：`authz.ACTION_MIN_ROLE` 的**每一个** action → 一个 self 作用域，
  或显式 `None`（永不授予智能体：覆盖 Gate / 销毁项目 / 管成员）；验收结论、联调 Gate
  结论与绑定 Flow 走 `task:manage`，属于显式管理授权而非人类身份；
- `ACTION_OWNER_GRANT_SCOPE`：代表 owner 行动时查哪个作用域 —— 有 `:owner` 变体的换成
  变体，没有的退回 self 作用域；
- `SCOPE_MIN_ROLE`：授予某作用域所需的最低项目角色（设置期的粗筛；硬边界是运行时按
  action 逐条判）。

穷尽性由 `tests/test_grant_policy.py` 直接比对两张键集合：只加 `ACTION_MIN_ROLE` 却忘了
给授权，会让「有项目角色但没有授权」变成一条静默放行路径，测试必须当场红。未知 action
在运行时是 `unknown_action`（fail closed），不是「不需要授权」。

**身份维度 `X-Shepherd-Acting-As: self|owner`**（#51 P5a）：

- 取值只认 `self` / `owner`（去空白、大小写不敏感；缺省 `self`）；写错 ⇒ 400
  `invalid_acting_as`（**不**默默当 self —— 那会让客户端以为它声明的维度生效了）；
- **只对智能体凭据有效**：人类 / app 本来就只有自己的身份，允许它们声明 `owner` 等于把
  「这个人是谁」变成请求参数 ⇒ 400 `acting_as_not_supported`；
- **不是 body 字段**：身份维度只来自 header，与「身份只来自凭据」同一条纪律；
- `self` ⇒ 项目角色按智能体算，但 **owner 的角色也必须够**（owner 天花板）；
  `owner` ⇒ 项目角色按 owner 算，任务责任仍按智能体算。

### 身份维度 `agent:<uid>`：人类所有者以自己绑定的智能体行动（0.5.3 · #393）

`X-Shepherd-Acting-As` 的第三个取值 `agent:<uid>` 走的是**另一条**路径：它不改变
「查哪一组授权」（那是 `self` / `owner` 两个维度的事），而是把**生效身份**
（effective identity）换成那个智能体 —— 于是授权 / 项目角色 / `assignee` /
`creator` / `claim.uid` 条件全部按它判，而审计记的仍是真实操作者。

**两层身份，永不变**：

- `effective`（`Subject.uid`，也是 `Authenticated.uid`）= `agent:<uid>` 指名的智能体；
- `actor`（`Subject.actor_uid` / `Authenticated.actor_uid`）= 人类凭据持有人。

授权判定读写前者，审计账本 `domain_events.actor_uid` 只写后者；两者不同时事件
payload 另带 `effective_uid`（一条事件就能还原「谁实际做的、以谁的身份」）。
`Subject.audit_uid` / `Subject.delegated` 是这两件事的唯一出口。

**核验顺序**（`api/auth.py::authenticate` + `flow/subjects.py::derive_agent_credential`）：

1. 解析并验原始凭据（仍是 human 凭据 —— 不交换凭据、不铸造 token，响应不返回任何
   凭据）；
2. 原始凭据的账号必须 `kind=human`（智能体不能声明另一个智能体 ⇒ 400
   `acting_as_not_supported`，不做 agent → agent；人类 / app 带 `owner` 的既有 400
   不变）；
3. 真实调用者的凭据 / 账号照旧全判（凭据有效 ≠ 账号还活着）；
4. 目标必须存在、`kind=agent`、有一条 `status=active` 的归属绑定且
   `owner_uid == 真实调用者`；**任一不成立一律 403 `not_owner`** —— 不区分「未知 /
   不是智能体 / 不是你的 / 已撤销」，分开报等于把「某个 uid 是不是 agent、归谁」
   变成可探测查询；
5. 用**当前 active 绑定**派生 effective 凭据：`uid=agent`、`owner_uid=真实调用者`、
   `authz_revision=绑定当前凭据纪元`、`acting_as=self`（**不做嵌套**）、`actor_uid=真实调用者`；
6. 派生出来的凭据走**同一套**六级 gate：归属 → 账号 → 授权 → 项目角色 → owner
   天花板。effective agent 的授权集合与项目角色就是天花板，人类 owner 关系**不**提升
   它（也不要求人类自己在项目里有成员行 —— 能力来源是「他授予这个智能体的」）。

**边界**：

- 只读 / 任务 / Issue 状态面可用；ownership 管理、grant 管理、owner-tier 审批这类
  人类专属动作按 effective agent 在「永不授予」集合上被拒 ⇒ 人类要行使它们用 `self`；
- `claim_identity` 语义不变：`task_claims.uid` 写 effective agent（这样智能体之后
  自己的凭据仍可 `start_run`）；`owner` 模式下 `assignee` / `first_owner` /
  `on_behalf_uid` 仍写 owner；
- 不新增迁移（审计用现有 `domain_events.actor_uid` + payload 的 `effective_uid`）、
  不新增配置键、不新增查询端点（客户端从 `GET /v1/owners/{ownerUid}/agents`
  与任务 / Issue 投影里的 `assignee` 拿目标 uid）；
- `flow/grant_policy.py` 的 `ACTING_AS_VALUES` 仍是 `("self", "owner")` —— 授权表里
  没有、也不该有「以别人身份」这一列；`parse_acting_as()` 是全仓唯一解析点，
  `agent:` 前缀与 `self` / `owner` 大小写不敏感、目标 uid 不折叠大小写。

**默认授权开关（#395）**：授权级查表失败后再看开关 —— `acting_as=owner` 且授权表里有
`(owner:delegate, owner)` ⇒ 视为覆盖 `ACTION_OWNER_GRANT_SCOPE` 的全部非 `None` 项
（`flow/grant_policy.owner_delegation_covers`，判据只此一处）。三条不变量：

- **永不授予先拒**：`scope_for_action` 返回 `None` 的动作在查表之前就已经落 `grant_missing`，
  开关碰不到它；
- **identity 声明不省**：不开 header（`acting_as=self`）时开关完全不参与（`self` 维度只看
  self 授权行）；
- **项目级照旧**：开关只过授权级，owner 角色 / 项目档位该拒还拒（`acting_as=owner` 时角色按
  owner 算）。

**owner 天花板只对「owner 在该项目里有成员行」生效**：owner 不是成员 ⇒ 不施加天花板。
理由是权力来源 —— 智能体的项目权限来自**项目管理员把它拉进项目**，不是 owner 转移过来
的；对「不存在的上限」二次折算会把所有「只加智能体、不加 owner」的既有部署在升级当天
打成 403，并把责任指向一个可能无权加自己进项目的人。

**项目角色天花板（#354）**：写项目成员时，对任何 agent 主体（`authz.owner_uid_of`
查得到人类 owner），请求的项目角色等级不得高于其人类 owner 在该项目里的角色等级 ——
越界 ⇒ 403 `role_exceeds_owner`（`details` 含 `owner_uid` / `owner_role` /
`requested_role` / `project_id`；判据 `authz.role_exceeds_owner`）。与上面的 owner
天花板同一边界：人类 owner 在该项目**没有有效成员行** ⇒ 不设上限。同一卡还放开
**成员给自己拥有的智能体授项目角色**（目标归属调用者、请求角色 ≤ 调用者角色 ⇒ 直接
执行；`authz.grant` / `propose_grant` 的 `allow_own_agent=True` 只由这条路径打开，
其余调用点与 `grant_to_sub_agent` 默认语义不变）。详见
[access-and-membership](access-and-membership.md) §8.2。

拒绝码两档，互不替代（都 403）：`grant_missing`（作用域没授 / 该动作永不授予智能体，
下一步找 owner 授权）、`owner_forbidden_role`（授权有但 owner 在目标项目角色不够，下一
步找 owner 提角色）。合并成一个 `forbidden_role` 会把责任指错人。

**`grant_missing` 诊断（#147）**：`has_scope` 失败、但该身份在目标项目的角色已经达到
`ACTION_MIN_ROLE[action]` 时，`_check_grant` 的 `Check.details` 带上机器可读字段
`role_satisfied=true`、`missing_scope=<scope>`、`project_role`、`next_action`
（`shepherd ownership grants set ...`，含现有授权与缺项的并集 —— 该命令是完整替换）；
`detail` 文本也写明「角色已满足，缺的是全局 grant scope」。角色不满足时只带
`role_satisfied=false` + `missing_scope`，不建议 `grants set`；无法查角色时保持原
错误语义（无附加字段）。永不授予（`scope=None`）分支保持原语义，不建议 `grants set`。
这只是诊断：**不改变**六级 gate 的判定顺序（授权级仍先于项目级）、不放行、不改
`level`/`code`。

两个**不评估**的口径（不评估 ≠ 通过）：

- `check_ownership=False`（仅「申请归属」这个 bootstrap 端点）—— 未绑定谈不上授权；
- `legacy_unbound`（存量凭据）—— 放行但留痕，**不**替它回填授权。

### 存量绑定的授权回填（#51 P5a）

授权在这一阶段变成运行时判据，而 P5a 之前有一批绑定是绕过 `confirm` 直接写表的（部署
脚本 / 离线修复 / 夹具）—— 它们有效却一行授权都没有，不回填就会在升级当天全部
`grant_missing`。

```bash
shepherd ownership backfill-grants            # 缺省只报告要补谁
shepherd ownership backfill-grants --apply    # 真的写库
```

四条边界：只补 `DEFAULT_SELF_GRANTS` 七项（**不推断** owner 组授权，那是 owner 的显式
决定）；只碰 active 绑定；只补「零授权」的（被刻意收窄到子集的 agent 一律跳过 —— 空集合
与被收窄在库里长得一样，后者是人的决定）；**不动 revision**（抬版本会让所有在跑凭据立刻
`authz_stale`，那正是这次升级要避免的事故）。`INSERT OR IGNORE` + 「零授权才补」两条
一起保证幂等。

### 存量数据的 reconcile（不是迁移回填）

`authz_revision` 列存在之前铸的凭据取值 `0`，一旦主体有 active 绑定（revision ≥ 1）
就必然 `authz_stale`。这是**设计如此**：不回填、不猜测旧值。legacy 放行只是
「升级当天别把存量集群按在地上」，**不是**一条可复用的长期豁免。恢复路径：

```bash
shepherd ownership reconcile               # 只读盘点：谁有 active 凭据却没有 revision / owner
shepherd ownership request --agent <uid> --owner <owner_uid>
shepherd ownership confirm --request <request_id> --actor <owner_uid> [--grant ...]
# 重新铸造 / 轮换凭据（旧 key 在下次请求即 stale）
```

`reconcile` 是**只读**的（`--dry-run` 是默认行为，flag 只为兼容脚本）：它按 uid 聚合
「`authz_revision=0` 或 `owner_uid=''` 的 active 智能体凭据」，给建议命令，
**不自动写库、不自动铸 key** —— 建立绑定是人的动作，不该由盘点顺手完成。

### 旧 profile 名别名迁移（0.1.4）

升级前的 `project_members.uid` 可能直接存着 profile 名（不是身份账本里的 uid），
与真实 ledger uid 并存。授权层**不做** profile 名解析（#74 定调），因此清理只走显式迁移，
不在运行时偷偷转译。两步显式运维命令：

```bash
shepherd ownership import-agents                                  # 存量 profiles → 身份账本（幂等）
shepherd ownership migrate-member-aliases --by <human_uid>        # 缺省 dry-run：只报告
shepherd ownership migrate-member-aliases --apply --by <human_uid>
```

**#141 起读侧兼容（不写库）**：Issue 指派与项目授权读路径（`authz.role_of` / `may`、
`issue:assign` 的目标成员校验）会把成员行与目标都归一到 canonical UID 再比较：合法 uid
直通、profile ID 走 `agent.json` uid / `shepherd:<profile>` legacy 别名 /
`deployment.flute.agent_id` 账本解析、`human:<external_id>` 走 `account_bindings`。
多来源冲突、停用账号、未知标识各自报解析错误，不猜、不放宽成字符串相等；已撤销成员仍拒绝。
**这只限读取侧**：不写成员行、不自动补 grant、不偷偷迁移存储；Issue 写入的
`assignee` / `assigner_uid` 始终是 canonical UID（`assigner_uid` 由调用者凭据 uid 落库）。
存量别名仍应由上面的显式迁移收敛，以保持存储与读路径一致。

- **别名来源**：只查 `identity_legacy_aliases`（`profile` 列跨 framework 取 distinct uid）。
  唯一 uid ⇒ candidate；多个不同 uid ⇒ `ambiguous` 跳过；没有匹配 ⇒ `unresolved` 跳过。
  `uid` 已在 `identities` 里、或以 `cli:` 开头、或无 profile 匹配的行一律跳过。**绝不猜**。
- **迁移动作**（同一 flow.db 事务）：目标项目没有 canonical uid 的 active 行 ⇒ 原地
  `UPDATE project_members SET uid = ?`（不新建行）；已有 active 行 ⇒ 按 `ROLE_ORDER` 保留
  较高角色，alias 角色更高时先把目标行升到该角色再撤销 alias 行（`revoked_at_ms=now`、
  `revoked_by=by`）。不使用 `revoke_member`（最后一个 owner 守卫不适用于这次显式迁移），
  但保证项目迁移后不会失去唯一的有效 owner。
- **事件**：每个迁移行写 `member.alias_migrated`（`resource_type="project"`、
  `resource_id=project_id`、`actor=by`；payload 含 `subject_uid`、`from_uid`、
  `role` / `role_before` / `role_after`、`merged`）；合并时目标角色被提升的，另写
  `member.role_changed`（payload 带 `subject_uid`、`from_role`、`to_role`）。事件写失败
  不回滚成员迁移（沿用 `flow.events.append` 降级口径）。
- **边界**：不动 `pending_grants`（输出里只提示存在，0.1.4 不迁移）、不碰 revoked 行、
  不新增表/列/迁移。`--apply` 时 `--by` 必须是身份账本里的 active human，否则拒绝退出非零。

---

## 九、owner-tier 项目动作审批（#110b）

项目作用域的破坏性动作从「非 owner 直接 403」升级为「可发起审批 → active human
项目 owner 决定 → 批准后原动作恰好执行一次」。复用现有 `approval_requests` 表
（**不新增表 / 不新增迁移**）；工具审批语义不变，两条路径只共享表结构。

### 9.1 端点

- `GET /v1/projects/{projectId}/approval-requests[?status=…]`：项目 owner 可见全部；
  其他项目成员只看到自己发起的；非成员 404 `project_not_found`（不泄露存在性）。
- `GET /v1/projects/{projectId}/approval-requests/{approvalId}`：仅 owner 或
  requester 可见（其他成员 403 `forbidden_role`）；不存在 / 跨项目 404
  `approval_not_found`。
- `POST /v1/projects/{projectId}/approval-requests/{approvalId}/decision`：
  body `{decision: "approve" | "reject", reason?}`。

### 9.2 发起（202，零业务副作用）

- owner-tier 动作：`project:delete`（`DELETE /v1/projects/{projectId}`）与
  `issue:delete`（`POST /v1/projects/{projectId}/issues/batch-delete`）。
- owner 直接走原路径（200）；角色低于 maintainer 仍 403 `forbidden_role`；
  maintainer+ 发起时只写一行 `status=pending` 的审批请求，返回 202，**不产生任何
  业务变更 / 领域事件**。参数校验（缺 reason、未知字段、`all` 与 `issue_ids` 冲突等）
  在发起前完成。
- 项目没有 active human owner 时返回 403 `approval_decider_unavailable`，不创建
  请求，也不降级为 agent / requester 自批。
- 审批请求创建遵守请求的 `Idempotency-Key`：同一项目 / 动作 / 发起人 / key 的重试
  返回同一审批视图，不新增 `approval_requests` 行；同 key 不同请求体返回
  `409 idempotency_mismatch`。该约束同时覆盖 `project:delete`、`issue:delete` 与
  `project:member_manage`。

### 9.3 决定（仅 active human 项目 owner）

- 非项目成员 ⇒ 404 `project_not_found`；requester 自批 ⇒ 403 `self_approval`；
  agent 身份或非 owner 成员 ⇒ 403 `forbidden_role`；无 active human owner ⇒
  403 `approval_decider_unavailable`。
- approve：在单个 `BEGIN IMMEDIATE` 事务里用
  `UPDATE … WHERE id = ? AND status = 'pending'` 条件更新 + `SAVEPOINT approval_exec`
  执行原动作。原动作成功则审批行落 `approved`（`result` 存响应投影）；执行失败则
  `ROLLBACK TO SAVEPOINT` 丢弃全部业务写入，审批行落 `failed` +
  `context.execution_error`，返回 409 `approval_execution_failed`。
- reject：仅落 `rejected`（含 `decision_reason`），不执行原动作。
- 已完成决定的回放：相同 decision ⇒ 幂等 200（不重复执行）；冲突 decision ⇒
  409 `approval_already_decided`；过期 ⇒ 409 `approval_expired`（状态落
  `expired`）。TTL 默认 3600 秒（`APPROVAL_TTL_SECONDS`），按服务端时间惰性投影。
- 并发决定由写锁串行化，只会有一次真实执行。
- 审计：`decided_by` / `decided_by_name` / `resolved_at`；批准后原动作的领域事件
  payload 追加 `requested_by` / `approved_by` / `approval_id`。凭据本身不写入审批
  记录、响应或事件。0.8.0（#405）起同事务再写 `decided_by_uid`（actor uid 经
  `identity_links` 归一后的规范 uid；[审批人规范身份](approval-identity.md)），
  `self_approval` 判定改用 `same_human()`（A 提议、B 批准若 A→B 已链接仍是自批）；
  响应投影不变。

### 9.4 验证

```bash
PYTHONPATH=$PWD/src python -m pytest tests/test_api_owner_action_approvals.py -q
```

测试覆盖：202 无副作用（项目 Issue 原样、无事件、审批行字段与快照）、owner 原路径
直通、developer 403 / 非成员 404、参数校验先于审批；list/detail 可见性与 status
过滤；approve 恰好一次 + 幂等 + 冲突 409、reject 不执行 + 幂等、project:delete
与 issue:delete 两条链路；非成员 / developer / agent owner / requester 自批 /
无 active human owner（发起与决定两侧）；过期不可决定；并发 approve 只执行一次；
执行失败（项目非空、expected_count 失配）无半截业务变更且记 `failed`；审计字段与
无凭据泄露。

---

## 十、快照边界（导出 / 导入）

归属是**活事实**，不是可搬运的属性。任何把 `agent_ownership` 导出去的东西
（备份快照、集群迁移清单、外部系统的 agent 名册、缓存里的「我的智能体」列表）
都只拿到**导出那一刻**的一行数据 —— 它**不包含**之后的撤销、换绑、改授权。

三条硬规矩：

1. **导入方必须按 `agent_uid + revision + status` 重新校验**，不能把快照里的
   `active` 当成永久事实：
   - 快照 / 缓存里的 `status != active` ⇒ 拒绝（`binding_revoked`）；
   - 快照里的 `revision` 与当下库里的值不一致 ⇒ 拒绝（`authz_stale`）——
     **不要**「版本对不上就按快照的来」；
   - 快照里的 `active` 只说明「导出那一刻是 active」，下一毫秒就可能被撤销。
2. **旧 revision 的凭据在快照导入后照样失效**：撤销把 `revision` +1 之后，
   凭据记着的旧值永远追不上。导入方不得因为「快照里写着 active + 某个 revision」
   就把旧凭据复活 —— 唯一判据仍是运行时六级 gate（§八），快照不是判据。
3. **撤销不同步快照是刻意的，不是遗漏**：没有回调、没有广播、没有「快照失效通知」。
   归属层只保证**自己库里的读**是当前的；跨系统一致性若靠推送，就要引入重试队列、
   乱序处理与「推送丢了怎么办」—— 那是把一张四行的表变成分布式系统。导入方每次
   用快照之前做一次本地的 `agent_uid + revision + status` 校验，代价是一次索引查询，
   收益是「撤销之后旧凭据不可能因为快照而复活」。

写路径这边还有一层对应的保证：`revoke` / `set_grants` / `confirm` 换绑都在事务内
读出 `revision`（撤销另加 `status`）再条件更新，命中 0 行 ⇒ `revision_conflict`
且整笔回滚（事件、授权、请求状态一条都不写）。所以「读到旧值 → 拿它去写」这条
最常见的快照式用法，在领域层就会显式失败，而不是静默覆盖。

一句话：**快照可以搬，判据不能搬。** 归属是否成立，永远问当下的 `agent_ownership`
（以及运行时 gate），不问快照。

---

## 十一、验证方式

```bash
PYTHONPATH=$PWD/src python -m pytest tests/test_identity_ownership.py tests/test_identity_store.py -q
# #28 P1c 运维 CLI（五组命令 + 幂等重放 + reconcile 只读）
PYTHONPATH=$PWD/src python -m pytest tests/test_cli_ownership.py -q
# #28 P1b 运行时 gate（六级链 + 归属五码 403 / 授权两码 403 映射 + 存量凭据）
PYTHONPATH=$PWD/src python -m pytest tests/test_subjects_ownership_gate.py \
  tests/test_api_ownership_errors.py tests/test_flow_subjects.py -q
# #28 P2a 五个端点（bootstrap 例外只开在申请 / 幂等重放 / 默认七项 / 410 / 403 / 契约）
# #28 P2b 撤销与 owner 反查（revision 递增 / 幂等撤销 / not_owner / 404 / reason 校验 /
# 撤销后旧凭据 binding_revoked / active·revoked 过滤 / 空名册 / owner_uid_mismatch）
# #28 P3 并发收紧（条件更新 + revision_conflict 409 + 快照边界）
PYTHONPATH=$PWD/src python -m pytest tests/test_api_ownership.py \
  tests/test_api_ownership_errors.py tests/test_api_contract_conformance.py -q
PYTHONPATH=$PWD/src python -m pytest tests/test_identity_ownership.py \
  tests/test_cli_ownership.py -q
# #377 身份读面（active owner 投影 / revoked·unbound·human·app 空串 / 批量解析
# 顺序·去重·上限 200·非法 body / D2 全局可见 / 只读不建库 / owner-only 端点不变）
PYTHONPATH=$PWD/src python -m pytest tests/test_api_identity_owner_surface.py -q
# #378 项目级 claim 身份策略（agent 默认不变 / owner 代领 / legacy·未绑定 fail closed /
# 同 owner 任意 active 智能体可 claim·complete / agent 模式不能按 owner 代领 /
# start_run 仍只认 claim.uid / 设置事件与读面投影 / 迁移 060 窗口）
PYTHONPATH=$PWD/src python -m pytest tests/test_claim_identity.py -q
# #393 双向 acting_as（human owner 以自己 active 绑定的智能体身份行动：
# 有效身份切换 / 审计记 actor / 非 owner·撤销·未知一律 403 not_owner /
# agent 用 agent:<uid> 与 human 用 owner 一律 400 / effective 仍是天花板 /
# claim.uid = effective agent / 不做嵌套）
PYTHONPATH=$PWD/src python -m pytest tests/test_acting_as_agent.py -q

# #395 默认授权开关（owner:delegate 只覆盖 owner 维度非 None 项 / 永不授予照拒 /
# 开关幂等 / 关闭只删一行 / self 维度零变化 / 审计 actor=owner / 契约+天花板）
PYTHONPATH=$PWD/src python -m pytest tests/test_grant_policy.py tests/test_grant_ceiling.py \
  tests/test_subjects_ownership_gate.py tests/test_identity_ownership.py \
  tests/test_api_ownership.py tests/test_api_ownership_errors.py -q
# 0.9.1 开通 API + B1 凭据纪元（POST /v1/identities 创建 / key mint / lost-key 重置 /
# 授权变更不使 key 失效 / 老库自愈回填 / 契约 203 个操作）
PYTHONPATH=$PWD/src python -m pytest tests/test_api_create_identity.py \
  tests/test_api_agent_keys.py tests/test_api_identity_directory.py \
  tests/test_api_contract_conformance.py -q
```

测试覆盖（`tests/test_identity_ownership.py`）：请求幂等、token 不落明文（逐表逐列 + 库文件与 WAL 原始字节）、惰性过期拒绝、非目标 owner 拒绝、重复 confirm 幂等、撤销后 revision 递增与旧 revision 判据失效、授权完整替换与事件条数、授权清单边界（未知 / 永不授予 / 身份维度不符）、老库重复初始化。

测试覆盖（`tests/test_api_ownership.py`，P2a）：未绑定 agent 用同一把凭据「能申请、读绑定仍 404」（例外只开一处）、同 `Idempotency-Key` 重放同 request_id 且 token 为空、请求体出现 `approved_by` / `owner_uid` 即 400、目标非人类 / 停用 / 查不到（400 / 400 / 404）、owner 确认 200 + `revision=1` + 默认 self 七项、非目标人确认 / 拒绝 403、过期 410、重复确认幂等、拒绝幂等且终态不可再确认（409）、读请求与读绑定的可见性（第三方 403）、响应无 `token_hash`、错误 message 无 uid / token。

测试覆盖（`tests/test_api_ownership.py`，P2b）：owner 撤销 200 + `status=revoked` + `revision` 递增 1 + 事件 `request/confirm/revoke` 顺序与 `reason`；重复撤销幂等（`revision` 不变、只有一条 revoke 事件）；第三方 human 403 `not_owner` 且绑定未被动过；agent 凭据 403 `kind_not_human`；未绑定 agent 404 `agent_not_bound`；请求体未知字段 400 `unknown_body_field`、`reason` 非字符串 400 `reason_not_string`、空串合法；撤销后旧凭据下一次业务请求 403 `binding_revoked`；owner 反查缺省只列 active、`include_revoked=true` 带 revoked、大小写不敏感、空名册 200 + `[]`、路径 owner 不匹配 403 `owner_uid_mismatch`、非法 `include_revoked` 400、未知参数 400、每项复用 `OwnershipBinding` 且无 `token_hash`。

测试覆盖（`tests/test_identity_ownership.py`，P3 · 并发与条件更新）：两个撤销同时到（`revision` 只 +1、只有一条 revoke 事件）；确认与管理员撤销相撞（最终只可能是 active 或 revoked，事件 `revision` 单调、旧 revision 凭据两种结局下都不可用）；改授权与撤销相撞（撤销赢 ⇒ `agent_not_bound` 且授权表原样；改授权赢 ⇒ 授权事件 revision 早于撤销事件，绝不出现 revoked 行上写新授权）；同一请求并发确认幂等；两个请求争同一 agent（一个 active、另一个 `ownership_exists`，输家请求仍 pending）；三个写方法的 CAS 分支用「事务内先读、注入一条竞争 UPDATE」覆盖（`revision_conflict` + 整笔回滚 + 重试成功）。

测试覆盖（`tests/test_api_ownership.py` / `tests/test_api_ownership_errors.py`，P3）：撤销与确认两处的 `revision_conflict` ⇒ 409（不是 500 / 403）、`details.reason` 同名、领域文案（含 uid）不搬运；命令层状态表 `http_status_for` 与接口层映射同口径，且该码已登记进 `ENVELOPE_CODES` 与契约 enum。

测试覆盖（`tests/test_cli_ownership.py`，P1c）：request → confirm → show → list → revoke 全链路的真实上屏、`--admin` 撤销与幂等撤销、同键重放不重显 token、非目标 owner / 未知作用域退出码 2 + 稳定 code、`show` / `list` 不建账本、`reconcile` 前后两个库字节不变（含 WAL 边车）。

测试覆盖（0.9.1 · #593 开通 API + B1 凭据纪元）：`tests/test_api_create_identity.py`（active human → 201、`kind=agent`、active 绑定 owner=调用者、默认 self 七项、事件 `provision`、无 key 泄漏；agent / app / 代理身份 403 `kind_not_human`；body 白名单与 `unknown_body_field`；事务失败无残留；`POST /v1/identities` 不被 `/identities/resolve` 遮蔽）；`tests/test_api_agent_keys.py`（`POST .../keys` 与 `.../keys/rotate` 判据顺序与全部错误码、`expires_at_ms: null`、第二把 key 追加语义、rotate 不需要旧 key 且作废全部 active 凭据含 bootstrap、无 active key 时可重试、uid / owner / grants / `revision` 不变而 `credential_revision += 1`、响应 `no-store`、明文不落库 / 日志 / 事件、`flow_db_unavailable`）；`tests/test_identity_ownership.py`（`credential_revision` 老库自愈回填 `= revision`、只读缺列兜底、授权变更只抬 `revision` 而不使 key 失效、revoke / 换绑抬两轴、`rotate_credential_revision` 的 CAS）。

人工核对清单（P1 接入前）：

1. `identity.db` 里四张表存在，且 `agent_ownership_events` 有 `reason` 列；
2. 一次完整的 request → confirm → revoke，`list_events` 依次出现 `request` / `confirm` / `revoke`，revision 从 1 走到 3；
3. 任何一次 `request_binding` 的返回值里的 token 在库里搜不到原文。

---

## 十二、项目级 `claim_identity` 与任务责任单位（0.5.1 · #378 · 迁移 060）

归属关系解决「这个智能体是谁的」，**不**自动决定「这条 Task 算谁的责任」。任务责任单位
由项目级设置 `projects.claim_identity` 显式选择（默认 `agent`，既有语义逐字不变）：

- **`agent`（默认）**：任务责任单位 = 领取的智能体凭据 uid。
  - `claim()` gate 4 只接受 `flow_tasks.assignee == subject.uid`；
  - `task_claims.uid` / `flow_tasks.assignee` / `issues.first_owner_uid` 都是智能体 uid；
  - `task_claims.on_behalf_uid` 为空串；
  - `complete_task` developer fallback 只认 `assignee == own.uid`（同 owner 的 sibling
    智能体不算 —— owner 归属不授予「代完成」）。
- **`owner`（代领）**：任务责任单位 = 智能体的责任主体（**active** 归属绑定的 owner）。
  - `claim()` gate 4 接受 `assignee in (subject.uid, subject.owner_uid)`，owner 取自核验后的
    `Subject.owner_uid`（active 绑定），**不取** legacy `agent_keys.owner_uid` 自述；
    legacy / 未绑定智能体 fail closed（`owner_unknown`）。
  - 新 claim 行写 `on_behalf_uid = owner`；`claim.uid` 仍是智能体凭据 uid —— 租约 / fence /
    接管 / `start_run` gate 3 都按 `claim.uid` 判，同 owner 的另一个智能体拿着别人的
    `claim_id` 也不能 `start_run`。
  - `flow_tasks.assignee` 与 `issues.first_owner_uid`（含无经办人时的自动指派）写 owner uid
    （看板显示人）。
  - `complete_task` developer fallback 接受 `assignee == own.owner_uid`：同一 owner 下任意
    **active 绑定**的智能体都可代领 / 代完成（D3，不限制到单个智能体）；同时保留
    `assignee == own.uid` 通道。
  - 读面：`task_claims.on_behalf_uid` 投影到 `Claim.on_behalf_uid` 与
    `TaskExecutionClaim.on_behalf_uid`；事件 `on_behalf` 已有 owner，不新增字段。

**写入入口**：`PATCH /v1/projects/{projectId}/task-settings`（maintainer · `project:update`），
body 字段 `claim_identity`（`agent` / `owner`，非法值 400），事件复用
`project.task_settings_changed`（payload `from` / `to` 含该字段）。

**切换语义**：切换设置**不改写存量 Task 的 `assignee`**，也不改已有 active claim 的
`uid` / `on_behalf_uid` / `fence` 身份。

- `agent -> owner`：新 claim 按新策略（`assignee == owner` 或空可领，写 owner uid）。
- `owner -> agent`：已写为 owner 的 Task 在 agent 模式下**不能**由智能体领取 / 完成
  （`assignee=owner != subject.uid`）—— 需 maintainer 改派，或先把项目切回 `owner`。

**与 `X-Shepherd-Acting-As` 的边界**（ADR 2026-12-13）：请求头 `X-Shepherd-Acting-As: owner`
仍然只影响项目角色 / 授权（以 owner 身份执行项目动作），**不改变任务责任**；任务责任
只由项目级 `claim_identity` 决定。

**迁移 060**：`projects.claim_identity TEXT NOT NULL DEFAULT 'agent'` +
`task_claims.on_behalf_uid TEXT NOT NULL DEFAULT ''`；读侧缺列 / 脏值一律兜底
`agent` / 空串（`flow/claim_identity.py` / `_row_text`）。
