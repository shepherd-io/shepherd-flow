# 智能体归属绑定

> 面向读者：改身份层、签发凭据、做门户权限页的贡献者 · 前置阅读：[统一身份](unified-uid.md)、[账号身份](account-identity.md)、[接入与成员](access-and-membership.md)
>
> 状态：**P0（数据与领域层）已实现**。运行时 gate（P1）、HTTP 端点（P2）、撤销并发（P3）、门户与契约（P4）按阶段推进，本文只描述已落地的那一层，并显式标出后面几层要接的口。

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

四张表与既有身份表**同库、同初始化入口**（`src/shepherd/identity_store.py::_ensure_schema` 的语句元组），老库重复执行即自愈。

### `agent_ownership` —— 当前事实

| 列 | 类型 | 语义 |
|---|---|---|
| `agent_uid` | TEXT **PK** | 智能体 uid；主键 ⇒ **一个 agent 只有一个 owner** |
| `owner_uid` | TEXT NOT NULL | 绑定的人类 uid |
| `status` | TEXT NOT NULL | `active` / `revoked` |
| `revision` | INTEGER NOT NULL DEFAULT 1 | **绑定、授权、撤销共用的一条版本线**，只增不减 |
| `created_at` | TEXT NOT NULL | 行的出生时间（换绑不改） |
| `confirmed_at` | TEXT NOT NULL DEFAULT '' | 最近一次确认时间 |
| `revoked_at` | TEXT NOT NULL DEFAULT '' | 最近一次撤销时间（重新绑定时清空） |
| `updated_at` | TEXT NOT NULL | 最后变更时间 |

索引 `idx_agent_ownership_owner(owner_uid, status)`：**一个人可以有多个 agent**，门户反查走它。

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
| `action` | TEXT NOT NULL | `request` / `confirm` / `reject` / `expire` / `revoke` / `grant` / `regrant` |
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
- `revoked` 之后**必须**重新 request + confirm；不存在「原地换绑」，也不需要（`agent_ownership` 是主键表，换绑只是重新激活同一行）。
- 终态（`rejected` / `expired` / `cancelled`）不可再确认；重复 `confirm` 幂等返回现状，重复 `reject` / `revoke` 同理。

### `revision` 的语义（P1 的判依据）

| 时刻 | revision |
|---|---|
| 首次确认 | `1` |
| 每次 `set_grants` | `+1` |
| 每次 `revoke` | `+1` |
| 撤销后重新确认（`regrant`） | `+1` |

凭据记录**签发时**读到的 revision；请求时若 `binding.revision != credential.authz_revision`，即判 `authz_stale`。因为只增不减，撤销前的旧凭据永远追不上新值 —— 不需要全量吊销该 agent 的其他 key。

---

## 四、授权模型

一条授权 = **（做什么，以谁的身份）**：

- `self`：以智能体自己的身份行动，受它自己的项目角色约束；
- `owner`：代表绑定的 owner 行动，受 **owner 的项目角色**约束，并额外加对象过滤。

**最终是否放行 = 绑定有效 ∧ 有对应授权 ∧ 原有 ACL 允许 ∧ 对象过滤通过。** 授权是天花板，不替代项目 ACL。

清单（第一版 17 项）：

- self 默认开启（确认时自动写入）：`issue:read`、`issue:write`、`task:read_own`、`task:work`、`project:read`、`file:read`、`file:write`
- self 默认关闭（需显式勾选）：`task:manage`、`version:manage`、`project:write`、`issue:archive`
- owner 组（默认全关）：`issue:read:owner`、`issue:write:owner`、`task:read:owner`、`task:work:owner`、`file:read:owner`、`file:write:owner`
- 永不授予：`ownership:manage`、`credential:issue`、`project:delete`、`member:manage`、任何 `admin:*`（数据层直接拒绝，管理员也绕不过）
- 第一版**不做**：`message:send:owner`、`memory:read:owner`、`memory:write:owner`

两条语义：

- **写隐含读**：持有 `issue:write` 即视为可读 `issue:read`（同资源域，含 `:owner` 变体）。存储仍分开 —— 查 `read` 时也接受同域的 `write`，查 `write` 只认 `write`。
- **作用域自带身份维度**：`:owner` 后缀的作用域只能以 `owner` 身份授予；把 self 作用域标成 `owner` 会被拒绝（否则「以 owner 身份读 issue」就能靠一个 self 授权伪装出来）。

---

## 五、领域层入口（`src/shepherd/identity_ownership.py`）

| 方法 | 语义 | 关键失败码 |
|---|---|---|
| `request_binding(agent_uid, target_owner_uid, *, idempotency_key, ttl_seconds=600)` | 发起请求，返回 `(request_id, claim_token)`；token 只返回一次 | `ownership_exists`（已绑定，须先 revoke）、`invalid_target_owner`（自己认领自己）、`invalid_uid`、`invalid_ttl` |
| `confirm(request_id, actor_uid, *, initial_grants=None)` | 目标 owner 本人确认；同事务写 active 绑定 + 默认 self 授权 ∪ `initial_grants` + 事件 | `request_not_found`、`not_target_owner`、`request_expired`、`already_decided` |
| `reject(request_id, actor_uid)` | 目标 owner 本人拒绝 | 同上 |
| `revoke(agent_uid, actor_uid, actor_kind, *, reason)` | owner 本人或 `admin` 撤销；`revision += 1` | `agent_not_bound`、`not_owner`、`invalid_actor_kind` |
| `set_grants(agent_uid, actor_uid, grants, *, actor_kind="human")` | **完整替换**授权集合；`revision += 1` | `agent_not_bound`、`not_owner`、`unknown_scope`、`scope_not_grantable`、`acting_as_mismatch` |
| `get_binding(agent_uid)` / `list_agents_of(owner_uid, *, include_revoked=False)` | 读事实（任何状态都返回；调用方自己判 `status`） | — |
| `get_request(request_id)` / `list_events(agent_uid)` | 读请求行与审计轨迹 | — |
| `has_grant(agent_uid, scope, acting_as="self", *, imply_write=True)` | **只看授权表**，不判绑定状态 | 未知作用域返回 `False`（不抛错） |

三条不变量：

1. **只有目标 owner 本人能确认 / 拒绝**：判据是 `actor_uid == request.target_owner_uid`，actor 由调用方从凭据解析（P2 的请求体里不接受 `approved_by` 之类的客户端字段）。
2. **token 只落哈希**：库里只有 `sha256`；幂等重放**不重发** token —— 拿不到明文比拿错强。
3. **任何状态变更同时写事件**：状态与事件在同一 `BEGIN IMMEDIATE` 事务里提交。惰性过期这条路径也一样：先置 `expired` 并写 `expire` 事件，**再**把错误抛给调用方（在事务之外抛，否则标记会被回滚）。

换绑（撤销 → 重新确认）会把授权集合**重置**成基线（默认 self 七项 ∪ 本次 `initial_grants`）：不静默继承上一次绑定给出的 owner 组权限。

---

## 六、P1 运行时接入（已落地）

P0 只落数据与领域方法；P1 把归属接进**签发**与**核验**两条路径。

### 6.1 凭据是归属的投影（`flow/credentials.py`）

- `mint_key()` 对 `kind=agent` 的主体**不再接受自述 owner**：owner 与 `authz_revision`
  都从 `agent_ownership` 的 active 绑定派生（`_derive_owner()`）。
  - 没有 active 绑定 ⇒ `OwnershipRequired`（`agent_not_bound`），**不落任何行**；
  - 显式传了与绑定不一致的 `owner_uid` ⇒ `ValueError`（既不静默采纳，也不静默改写）；
  - 人类 / app 主体原路返回：`owner_uid` 沿用登记值，`authz_revision = 0`（不参与新鲜度判定）。
- `rotate_key()` 对智能体**重新派生**当前绑定，并把版本抬到当前值 —— 所以
  「撤销 → 重新绑定 → 轮换」是存量机器拿到可用凭据的路径；绑定已撤销则拒签。
- 列：`agent_keys.authz_revision INTEGER NOT NULL DEFAULT 0`，**只由 `mint_key()` 写**。
  任何 `UPDATE agent_keys SET authz_revision` 都是错的（版本必须与「签发那一刻」绑定）。
  声明有两处、必须同步：`flow/db.py` 的建表 + `_RUNTIME_COLUMN_DDL`，
  以及 `migrations/040_agent_key_authz_revision.sql`（可审阅契约与 repair 基线）。

### 6.2 核验链从四级变五级（`flow/subjects.py`）

```
authenticated → account_active → ownership → project_authorized → task_responsible
```

`ownership` **只对 `kind=agent` 生效**（人类 / app 直接通过 —— 归属是 agent→human
的关系，把人类卷进来只会凭空多一个失败点）。判定顺序与各自的稳定码：

1. 账本不可用 / 缺表 ⇒ `agent_not_bound`（**fail closed**：按没有绑定处理，不假定放行）；
2. 没有绑定 ⇒ `agent_not_bound`；
3. 绑定不是 active ⇒ `binding_revoked`；
4. owner 不是人类 / 已停用 / 不在账上 ⇒ `owner_inactive`；
5. `credential.authz_revision != binding.revision` ⇒ `authz_stale`；
6. 动作按 `ACTION_SCOPES` 归到资源域后没有对应授权 ⇒ `permission_denied`
   （未知动作**不在**此级判，留给 `project_authorized` 报 `unknown_action`）。

这六个码在 API 层统一映射 **403**（`api/errors.py: ownership_denied`）：
调用方身份已经确定，拒的是「归属 / 授权」，不是「你是谁」；合并成 `forbidden`
会让客户端不知道下一步该做什么。

### 6.3 存量数据的 reconcile（不是迁移回填）

本列存在之前铸的凭据 `authz_revision = 0`，一旦主体有 active 绑定（revision ≥ 1）
就必然 `authz_stale`。这是**设计如此**：不回填、不猜测旧值，按下面这条路径恢复：

```bash
shepherd ownership list-unbound            # 谁有 active 凭据却没有 active 绑定
shepherd ownership request --agent <uid> --owner <owner_uid>
shepherd ownership confirm <request_id> --owner <owner_uid> [--grant ...]
# 重新铸造 / 轮换凭据（旧 key 在下次请求即 stale）
```

CLI 六个动作（`request` / `confirm` / `reject` / `revoke` / `grants` / `list-unbound`）
一律转调 `OwnershipStore`：事务、事件与 revision 都在那里，CLI 不写 SQL。

---

## 七、本层不做什么（领域模块边界）

- **不做并发条件更新**：写方法已在 `BEGIN IMMEDIATE` 里，但「撤销与确认竞争」的显式用例与 `WHERE revision = ...` 的全面收紧属 P3；
- **不提供 HTTP**：七个端点属 P2；本层不接触 FastAPI / 请求体；
- **不碰 `identities` / `account_bindings`**：身份账本与渠道绑定维持原语义 —— 归属是**人与人之间的关系**，不是渠道绑定。

已知限制：

- 撤销**不同步**到已导出的快照（P3 文档要写清导入方必须重新校验）；
- 授权是资源域级，没有单条 issue / 单个任务的 ACL；
- 「在途请求不中断」：已进入执行的调用跑完，下一次调用才按新 revision 判定。

---

## 八、验证方式

```bash
PYTHONPATH=$PWD/src python -m pytest tests/test_identity_ownership.py tests/test_identity_store.py tests/test_flow_ownership_gate.py -q
```

测试覆盖（`tests/test_identity_ownership.py` · P0 领域层）：请求幂等、token 不落明文（逐表逐列 + 库文件与 WAL 原始字节）、惰性过期拒绝、非目标 owner 拒绝、重复 confirm 幂等、撤销后 revision 递增与旧 revision 判据失效、授权完整替换与事件条数、授权清单边界（未知 / 永不授予 / 身份维度不符）、老库重复初始化。

测试覆盖（`tests/test_flow_ownership_gate.py` · P1 接入层）：签发 gate（无绑定拒签且不留行 / owner 派生 / 显式 owner 不一致报错 / 人类不受影响）、轮换重新派生与撤销后拒签、运行时五级里六个拒绝码逐一命中（含账本缺失 fail closed、人类与 app 零回归）、`ACTION_SCOPES` 与 `ACTION_MIN_ROLE` 逐键一致、迁移列与 `_RUNTIME_COLUMN_DDL` 一致、存量 0 版本判 stale、API 403 映射、CLI 六个动作（request → confirm → mint → revoke / grants 抬版本 / list-unbound 报存量）。

人工核对清单（P1 接入前）：

1. `identity.db` 里四张表存在，且 `agent_ownership_events` 有 `reason` 列；
2. 一次完整的 request → confirm → revoke，`list_events` 依次出现 `request` / `confirm` / `revoke`，revision 从 1 走到 3；
3. 任何一次 `request_binding` 的返回值里的 token 在库里搜不到原文。
