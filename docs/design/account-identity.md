# 智能体身份：独立 ID 与主子关系

> 每个智能体拥有一个 16 位、不可变、无语义的独立 ID；人类可读的 handle 与显示名只是它的外衣。主子关系单独存表，不进入 ID、不参与鉴权。
> **面向读者**：改牧笛注册/路由、改适配器身份拼装、做多实例部署的贡献者。
> **前置阅读**：[A2A 契约](../contracts/a2a-contract.md)、[牧笛适配器](flute-adapter.md)

---

## 一、问题

多台机器各自安装一套框架后，身份会撞：

1. **agent_id 是注册表主键**，两台都用默认 profile 名时，第二次注册直接被拒（409），而不是「两个同名的人」
2. **显示名是唯一约束**，人类看到的两个「管理员」无法区分，消息归属只能靠猜
3. **身份拼装散落多处**：适配器工厂可配 `agent_id`，但出站通道与消息工具各自硬编码 `shepherd:<profile>` ⇒ 可能出现「注册成 A、发消息自称 B」
4. **没有账号概念**，无法表达「同一个人/组织名下的多台部署」，也无法把「哪台机器」写进身份

结果：跨机联网时，区分只能靠人工约定，而约定不被系统强制。

---

## 二、市场对照

四家做法不同，但三条结论一致。

**GitHub**：用户对象同时有 `login` 与数字 `id`。官方 API 文档明确写着 `id` 是持久标识、`login` 会随时间变化；用 id 查用户才不会被改名影响。生态里的实践也是「按 id 存关系，按 login 显示」。

**Stripe**：所有对象 ID 带类型前缀（`cus_`、`pi_`），不可变，按字符串存储。前缀只用来**一眼看出类型**，不承载归属或层级。

**Twilio**：账户 ID 是 34 位 SID（`AC` + 32 位十六进制）。子账号**有自己的 SID**，父子关系存在独立字段 `owner_account_sid` 里。也就是说层级完全不进 ID，且子账号凭据不能反向操作父账号。

**AWS Organizations**：账号 ID 是 12 位数字，组织内的管理账号/成员账号关系由 Organizations 维护（含 OU 层级），账号 ID 本身看不出谁是父。

归纳成三条：

1. **身份 ID 不承载语义与层级** —— 随机生成，永不复用
2. **人类可读名可改，ID 不可改** —— 改名时只更新 handle，引用关系不动
3. **归属关系单独存** —— 关系表或关系字段，与鉴权解耦

这正是「每个智能体一个独立 ID + 主子关系单独存」的市场依据。

---

## 三、模型

四个概念，各自独立：

- **agent_uid** —— 16 位、不可变、全局唯一、无结构。**所有内部引用只用它。**
- **handle** —— 人类可读的短名（如 `muyangren`），**全局唯一**（不按主账号分域）、可改（冷却 30 天），寻址时作为便捷别名
- **display_name** —— 纯展示，**不唯一**，允许两台机器都叫「牧羊人」
- **relation** —— 主子/归属关系，单独一张表，**只表达关联，不授予任何权限**

```
agent_accounts(uid, handle, display_name, framework, status)
      │
      ├── agent_keys(uid, key_hash, label)                    # 凭据
      └── agent_relations(parent_uid, child_uid, relation)     # 关系，不是权限
```

关键纪律：

- **寻址只认 uid 与 handle**，不认 display_name（它不唯一，认它会歧义）
- **主子关系不影响鉴权**：子账号的凭据不能操作父账号，反之亦然（Twilio 的做法）
- **ID 不含 profile / 账号 / 机器名**：迁移、改名、换机都不动 ID

---

## 四、ID 规格

- 长度固定 **16**
- 字符集 **Crockford Base32**（`0-9` + `A-Z` 去掉 `I` `L` `O` `U`）—— 避免 0/O、1/I 在口头与手抄时混淆
- 空间：32^16 ≈ 1.2 × 10^24，随机生成足够
- 生成：服务端用 CSPRNG 生成，插入冲突则重试（不做「按时间/机器」编码）
- 大小写不敏感输入，存储与展示统一大写
- 展示分组：`9F2K-Q7M4-XPRT-6VWZ`（分组只为肉眼可读，存储不带连字符）

**不加类型前缀**：类型由记录本身承担；前缀一旦加了，就会有人拿它做判断，等于把语义又塞回 ID。

---

## 五、服务端结构

```
agent_accounts(
  uid           TEXT PRIMARY KEY,          -- 16 位
  handle        TEXT NOT NULL UNIQUE,      -- ^[a-z0-9][a-z0-9-]{2,31}$
  display_name  TEXT NOT NULL,             -- 允许重名
  framework     TEXT,
  status        TEXT NOT NULL DEFAULT 'active',
  created_at    TEXT NOT NULL
)

agent_keys(
  uid        TEXT NOT NULL,
  key_hash   TEXT NOT NULL,                -- 只存哈希
  label      TEXT,
  owner_uid  TEXT NOT NULL DEFAULT '',     -- 责任主体（验收独立性判据；030 起）
  created_at TEXT NOT NULL
)

agent_relations(
  parent_uid TEXT NOT NULL,
  child_uid  TEXT NOT NULL,
  relation   TEXT NOT NULL,                -- owner | member | delegate
  status     TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL,
  PRIMARY KEY (parent_uid, child_uid)
)

agent_aliases(
  alias TEXT PRIMARY KEY,                  -- 历史 id / 旧 handle
  uid   TEXT NOT NULL,
  note  TEXT
)
```

消息表把 `sender` / `target` 从「字符串 agent_id」改为 `sender_uid` / `target_uid`，写入前必须先解析到 uid；解析不到则拒绝（不落一个「看起来像 id」的字符串）。

`relation` 的取值目前只用于展示与统计。**不要**在鉴权路径里读它——那会把「归属」和「授权」重新耦合，正是本次要拆开的东西。将来若需要代管能力，另建 `agent_grants(grantor_uid, grantee_uid, scope)`。

唯一性由注册中心保证，不靠命名约定：`uid` 主键、`handle` 唯一；`display_name` **不设唯一约束**（两台机器都叫「牧羊人」是正常情况）。冲突一律 409，不做静默覆盖。

**handle 的唯一性是全局的，不是「主账号内唯一」。** 一旦按主账号分域，跨账号寻址就得写成 `handle@主账号`，等于把刚删掉的复合身份又请回来；而且删掉一条主子关系会连带改变可达性，正是要避免的功能耦合。

同名需求由 `display_name` 满足：两台机器显示都叫「牧羊人」，handle 用 `muyangren-a` / `muyangren-b` 区分。人眼看到的是显示名，机器寻址用的是 uid。

---

## 六、API

**注册智能体**（平台管理员或邀请码）

```
POST /api/v1/agents
{ "handle": "muyangren", "display_name": "牧羊人", "framework": "shepherd" }
→ 201 { "uid": "9F2KQ7M4XPRT6VWZ", "handle": "muyangren", "agent_key": "<一次性明文>" }
```

**接管既有身份**（申报 `legacy_id`：能解析到账号就接管，**不新建** —— 重复注册幂等）

```
POST /api/v1/agents
{ "legacy_id": "shepherd:muyangren", "handle": "muyangren-a",
  "display_name": "牧羊人", "framework": "shepherd" }
→ 201 { "uid": "<既有 uid>", "handle": "<既有 handle>", "agent_key": "<新明文>",
        "adopted": true }
```

判定顺序：`legacy_id` 解析得到既有账号 ⇒ 接管（复用 uid、轮换凭据、账号总数不变）；
解析不到 ⇒ 走普通新建（`handle` 冲突仍然 `409`）。

### 6.1 接管鉴权边界

- **回环来源**（`127.0.0.1` / `::1`）**且**该账号尚无任何 `agent_key` ⇒ 邀请码即可接管
  （装机首启的常态：回填账号先建、客户端首启再来接管）
- **公网来源**，或**该账号已有 key** ⇒ 必须 `admin token`；只有邀请码 ⇒ `403`
  （`adoption_requires_admin` / `identity_already_claimed`）
- 已有 key 的账号不再被「顺手」接管：否则任何拿到邀请码的人都能把在线身份挤下线
- **名字守卫**：`handle` 必须是该存量身份自己的名字（`muyangren` / `shepherd-muyangren`
  或 `<前缀>-…`）；`shepherd:muyangren` 配 `other-agent-a` ⇒ `400`。它防的是身份混淆，
  **不是**鉴权边界 —— 鉴权只看凭据
- 接管**不改** `handle` / `display_name`（改名走 `POST /api/v1/agents/self/handle`），
  旧 `shepherd:<profile>` 别名照旧可投递

**轮换凭据**

```
POST /api/v1/agents/self/keys      Authorization: Bearer <agent_key>
→ 201 { "agent_key": "<新明文>" }        # 旧 key 立即失效
```

**目录**

```
GET /api/v1/agents/{uid}
GET /api/v1/agents?handle=muyangren
→ { "uid": "...", "handle": "...", "display_name": "...", "status": "active" }
```

**改 handle**（冷却 30 天，旧 handle 自动进别名表）

```
POST /api/v1/agents/self/handle     Authorization: Bearer <agent_key>
{ "handle": "muyangren-a" }
→ 200；30 天内再次改名 ⇒ 429
```

**关系**

```
POST /api/v1/relations            Authorization: Bearer <parent agent_key>
{ "child_uid": "…", "relation": "member" }
→ 201；子账号不能反向建关系，也不能操作父账号资源
```

**发送**

```
POST /api/v1/messages/to          Authorization: Bearer <发送方 agent_key>
{ "to": "<uid 或 handle>", "content": "...", "type": "chat" }
→ 201 { "resolved_target": "<uid>", ... }
```

解析顺序：uid → handle → 别名表。**不查 display_name**；查不到就 404 并附一句「用 uid 或 handle 寻址」。

### 6.2 集合读面与授权边界（项目范围身份枚举）

身份读面此前只有点读（`GET /v1/identities/{uid}`）、批量解析（`POST /v1/identities/resolve`）
与外部解析（`GET /v1/identities/lookup`）—— **没有集合枚举**。本段补的是**项目范围**的
枚举，不是整库目录：0.7.2 时 `GET /v1/identities` **不存在**（整库目录另走 §6.3 的 app
scope 授权模型，0.7.3 设计）。

```
GET /v1/projects/{projectId}/identities?kind=&status=&limit=&cursor=
```

- **只返回该项目的当前有效成员**（`project_members.revoked_at_ms IS NULL`）：先按
  `project_members` 既有 keyset `(granted_at_ms, id)` 取一页，再**批量**取身份投影 ——
  身份账本与 `flow.db` 分库，**不能跨库 JOIN**。单次请求最多扫描 200 个成员行（扫描
  上限），整窗一次批量投影（查询次数不随条目数增长）。
- **权限复用 `project:read`**（与 `/v1/projects/{projectId}/members` 同一口径）：非成员、
  项目不存在 ⇒ 404 `project_not_found`，两者响应逐字相同（不泄露存在性）。不新造
  `identity:read`、不新造 platform-admin。
- **条目形状**：`GET /v1/identities/{uid}` 的投影（含可见 `attributes`）+ `project_role`
  （当前有效成员角色）。成员在 `project_members` 里但账本还没有行的，照旧出现
  （`exists:false` 最小投影 + `project_role`）。投影里的 `last_seen_at_ms` 按 §6.4 的
  可见性随条目带出（0.7.3 起；共享项目的读者拿得到值，`exists:false` 最小投影为
  `null`）。
- **查询参数闭集** `limit` / `cursor` / `kind` / `status`（未知参数 400
  `unknown_parameter`；`offset` 400 `offset_not_supported`）。`kind` 只认 `human` /
  `agent`（`app` 等其余取值 400 `invalid_kind`）；`status` 只认身份账本的合法枚举
  `active` / `disabled`（其余 400 `invalid_status`）；空值等同不过滤。
- **游标**：签名 scope 绑定 `(projectId, viewer_uid, kind, status)` —— 跨项目 / 跨主体 /
  换过滤条件复用游标 ⇒ 400 `invalid_cursor`。过滤 `kind` / `status` 命中率低或扫描窗口
  用尽时，页可能不足 `limit`（可为空）并照旧带 `next_cursor`：按游标继续翻即可，
  不重复、不漏行；`next_cursor` 为 null 才是真的翻完。

验证：`tests/test_api_project_identities.py`；契约见
[api-v1.yaml](../contracts/api-v1.yaml) 的 `/v1/projects/{projectId}/identities`。

### 6.3 全局身份目录（`GET /v1/identities`，0.7.3 · #425）

> **已落地（0.7.3 · M1，基于 `main = bdc5f42c`）**：`src/shepherd/api/app.py`（路由 `GET /v1/identities` → `_identity_directory`、`_identity_projections` 的 `last_seen_at_ms`）、`api/reads.py::list_directory_identities`、`flow/identity_attributes.py`（`SCOPE_DIRECTORY` / `IDENTITY_APP_SCOPES` 三值）、`docs/contracts/api-v1.yaml`（新 path + `IdentityDirectoryPage`，195 → 196 操作）；测试 `tests/test_api_identity_directory.py`。

0.7.2 只做了 §6.2 的**项目范围**枚举，整库目录留白（当时结论：需要一个尚不存在的系统级
授权模型）。本节把它补完 —— 不新造人类角色、不引入可伪造 header，把「实例级目录读」做成
**已在用的 app 能力标签**多一个取值（`app_profiles.scopes`）。本节是 0.7.3 · #425 的
设计定稿；实现清单与验收见 §6.6。

#### 6.3.1 授权：谁可调用

唯一判据（读点复用 `flow/identity_attributes.py::app_scopes()`）：

1. 有效 bearer 凭据（`api/auth.py::authenticate` 认证通过，任意受众）；
2. 凭据的 **effective uid** 是身份账本里 `kind='app'` 且 `status='active'` 的身份；
3. 该 uid 的 `app_profiles.scopes` **精确**含 `identity:directory:read`（逗号分隔、
   `strip`、大小写敏感；缺行 / 缺表 / 坏数据 ⇒ 空集，fail closed）。

- **证明只来自账本**：能读到 scopes 的前提是持有一把属于该 app uid 的 `agent_keys`
  凭据；能力（scope）与身份（uid）都在同一账本里。请求头 / 请求体没有任何字段可以声明
  它们 —— 不加 `X-Admin` 之类自述 header（自述不是证明），也不加 query 口令参数。
- **拒绝口径**：三条件任一不满足 ⇒ `403 forbidden`，`details.reason =
  identity_directory_scope_required`。人类凭据、智能体凭据、无 scope 的 app、老库缺
  `app_profiles` 表 —— **响应逐字相同**（不区分「你是不是 app」）。无凭据 / 凭据无效
  照旧 401。
- **为什么不是人类角色 / platform-admin**：`authz.ROLE_ORDER` 只有项目四级角色，内核
  没有系统级角色表；HTTP 面证明不了 platform-admin（只有进程内 `resolve_operator` 的
  unit 证明，见 [custom-fields](custom-fields.md) §9.3.4），所以不给任何人类开这条门。
  人类要看全库名单走运维 CLI / 直读。
- **不是新表、不是第二套授权模型**：scope 是「单个 app 的能力标签」（账本数据），不进
  `ROLE_ORDER`、不进 `project_members`、与 `workflow:manage` 无关；不引入角色表。
- **默认关闭**：`IdentityStore.upsert_app(scopes=())` 缺省空集；内置 app（通知桥等）也
  **不**自动带；老库 = 无 scope = 403。
- **授予 / 收回**（运营入口唯一，与 [custom-fields](custom-fields.md) §9.3.3 同一个
  CLI）：`shepherd identity app-scope set <app-uid> --scopes identity:directory:read`
  （`--scopes ""` 收回）。scope 闭集 `IDENTITY_APP_SCOPES` 从 2 值扩到 3 值 —— 常量
  `SCOPE_DIRECTORY = "identity:directory:read"` 加在 `flow/identity_attributes.py`；
  `flow/commands.py::set_identity_app_scopes` 的闭集校验自动生效，判定逻辑不改。
  - **审计**：写 `app_profiles.scopes` 的同事务写 `identity.app_scope_changed`
    （`resource_type='identity'`、`resource_id=<app uid>`、payload `before` / `after` /
    `actor` + `IDENTITY_OVERRIDE_OPERATOR_FIELDS` 的 operator 证明；
    `project_id=''` ⇒ 不进项目事件流、不进 automation trigger 目录）。
  - **枚举调用本身不写事件**：读面与 `GET /v1/identities/{uid}` 同节奏，不逐次写
    `domain_events`（一次翻页几十个请求，写事件等于自造写放大）。可追溯性 = scope 现值 +
    `identity.app_scope_changed` 历史 + API 访问日志。
- **不可自授**：没有任何 HTTP 写面能改 `app_profiles.scopes`（`PUT
  /v1/identities/{uid}/attributes` 只写 `field_values`，`PATCH /v1/identities/{uid}` 只写
  `nickname`）。开目录只能进程内 CLI。
- **`X-Shepherd-Acting-As` 借不到道**：scope 按 **effective uid** 判。app 凭据带
  `owner` ⇒ 400 `acting_as_not_supported`（`owner` 维度只对 agent 凭据有效）；人类凭据
  带 `agent:<uid>` 的 effective 是 agent（`kind='agent'` ⇒ 不满足条件 2）。
- **项目范围路由不变**：`GET /v1/projects/{projectId}/identities` 仍 `project:read`，不
  要求 directory scope；反过来，持 directory scope 的 app 读项目路由照旧「非成员 / 项目
  不存在 ⇒ 404 `project_not_found`」—— 全局 scope 不绕项目隔离。
- **与点读面的关系**：`GET /v1/identities/{uid}`、`POST /v1/identities/resolve`、
  `GET /v1/identities/lookup` 照旧**任何已认证主体**可用（它们要求调用方已知 uid / 外部
  键）；枚举是唯一能**发现未知 uid** 的读面，所以只有它挂授权。

#### 6.3.2 API 契约

```
GET /v1/identities?kind=&status=&limit=&cursor=
Authorization: Bearer <持 identity:directory:read 的 app 凭据>
→ 200 { "items": [<IdentityProjection>...], "next_cursor": "<opaque>" | null }
```

- **查询参数闭集**：`kind` / `status` / `limit` / `cursor`（空值 = 不过滤）。`kind` ∈
  `human` / `agent` / `app`（账本 `KINDS` 三值，其余 400 `invalid_kind`）—— 与 §6.2
  不同：那里是项目成员目录（`app` 不属成员），这里是账本目录；`status` ∈ `active` /
  `disabled`（其余 400 `invalid_status`）；`limit` 走 `pagination.clamp_limit`（默认
  50 / 上限 200）；`offset` ⇒ 400 `offset_not_supported`；未知参数 / 重复参数 ⇒ 400
  （复用 §6.2 同一套参数解析）。
- **不提供 `project_id` 过滤**（决策）：项目维度就是 §6.2 的项目路由。把项目过滤塞进
  目录会让一次查询同时依赖 scope 与项目成员关系（有 scope 但不是成员 ⇒ 空页还是 404？），
  两套授权混进同一个查询还要再定一套错误码。要「某项目的名单」走项目路由。
- **排序与 keyset**：`ORDER BY created_at ASC, uid ASC`，主游标 `(created_at, uid)`。
  账本单表单库（与 §6.2 跨 `project_members` / 身份账本不同），过滤直接落 SQL `WHERE`，
  一次取 `limit + 1` 行 ⇒ 页恒满，短页只可能出现在最后一页（没有 §6.2 的扫描窗口与空
  页）。`next_cursor` = 本页最后一行 `(created_at, uid)` 的签名串；翻完为 `null`。
  - `created_at` 是本地时间串（秒精度），同秒多行由 `uid` 升序补齐全序；存量空串行排最
    前，稳定性不受影响。
  - 翻页期间新身份追加在尾部（`created_at` 更大）⇒ 已翻过的行不重复；身份不删除（只有
    `disabled`）⇒ 不漏行；中途换 `kind` / `status` ⇒ 游标 scope 拒绝（见下）。
- **游标签名 scope** = `(kind, status, viewer_uid)`（`flow/pagination.py` 同一设施，标签
  与 §6.2 不同）：跨过滤 / 跨主体 / 跨路由复用 ⇒ 400 `invalid_cursor`；篡改 / 垃圾串同
  码。
- **条目 = `IdentityProjection`**（与 `GET /v1/identities/{uid}` 逐字段同形状，含可见
  `attributes` 与 `last_seen_at_ms`），**不带** `project_role`（目录不是项目上下文）；
  行来自账本本身 ⇒ 不会出现 `exists:false` 最小投影。
- **响应 schema**：新增 `IdentityDirectoryPage`（`items: [IdentityProjection]` +
  `next_cursor: string|null`）；`IdentityProjection` 增恒定键 `last_seen_at_ms`（进
  `required`）。
- **路由顺序**：`/v1/identities` 是静态路径、比 `/v1/identities/{uid}` 少一段；与同前缀
  既有静态路由（`GET /v1/identities/lookup`、`POST /v1/identities/resolve`）同层登记
  进 `_READ_ROUTES` / `RouteSpec`，静态优先于 `{uid}`。测试钉住：`GET /v1/identities`
  命中目录、`GET /v1/identities/lookup` 仍命中 lookup、`GET /v1/identities/<uid>` 仍命中
  detail。
- **写方法**：`POST` / `PUT` / `PATCH` / `DELETE /v1/identities` ⇒ 405（只读路由，与
  §6.2 同口径）。
- **契约新增**：**1 条 path / 1 个操作**（`GET /v1/identities`）；契约操作总数
  **195 → 196**；**无新错误码**（复用 `forbidden` / `invalid_kind` / `invalid_status` /
  `invalid_cursor` / `unknown_parameter` / `offset_not_supported`）。`info.version` 已由
  0.7.3 发布准备升为 0.7.3，`docs/README.md` 的操作数（196）已与契约逐条对账。

#### 6.3.3 可见属性裁剪

- 复用 §9.2 的同一裁剪（`flow/identity_attributes.py::attribute_value_maps` /
  `visible_identity_fields`），查看者 = 调用凭据 uid（app）；不写第二套规则。
- app 通常没有 `project_members` 行 ⇒ `project` 档读不到（若该 app 真是某项目的 active
  成员，同一条 SQL 照常让它读到 —— 不特判）；`managers` 档只认本人 / active owner /
  进程内 platform-admin。因此全局目录实际只带 `public` 档属性（目标就是自己时另加
  `managers`）。
- 批量一次（定义 1 次 + 值 1 次 + 共享项目至多 1 次，不随条目数增长），与点读逐项一致。

### 6.4 `last_seen_at`：最近一次露面（0.7.3 · #425）

> **已落地（0.7.3 · M1，基于 `main = bdc5f42c`）**：`identity_store.py`（`last_seen_at` 列 + `_ensure_schema` 幂等补列 + `touch_last_seen` + 300 秒限频）、`flow/identity_attributes.py::last_seen_visible`、写入入口（`api/auth.py::authenticate` 持有人在 `agent:<uid>` 派生之前；`_portal_exchange` / `_agent_exchange` / `_agent_enrollment`；`gateway/feishu_identity.py::resolve_sender_id`（含缓存命中）；`plugins/platforms/web/identity_link.py::ensure_uid`；`plugins/platforms/web/embed.py::_resolve_or_error`；`plugins/platforms/flute/adapter.py::sender_uid_of`）；测试 `tests/test_identity_last_seen.py`。

#### 6.4.1 语义与字段

- **语义**：该 uid **最近一次通过认证、或作为身份被解析出来并记为「在场」**的时刻。
  best-effort 记录（限频见 §6.4.2），**不是**在线状态，也不是「最后一次业务动作」的时
  间。
- **唯一数据源**：身份账本 `identities.last_seen_at`（`TEXT NOT NULL DEFAULT ''`，本地
  时间 `YYYY-MM-DD HH:MM:SS`，与 `created_at` / `updated_at` 同一个 `_now()` 口径）；
  空串 = 从未记录（未知）。**不**从 `runtime.db` 会话表 / `audit.db` / `domain_events`
  派生，也不建第二张「活动流水」表（见 §6.7）。
- **契约字段**：`IdentityProjection.last_seen_at_ms`，类型 `integer | null`（Unix epoch
  毫秒；`null` = 未知，或对调用者不可见 —— 两者**刻意不区分**，见 §6.4.4）。
  - 为什么叫 `last_seen_at_ms` 而不是裸 `last_seen_at`：契约里的时间字段绝大多数是
    `*_at_ms` 整数（`archived_at_ms` / `created_at_ms` / `occurred_at_ms` …）；本地时间
    串没有时区、客户端要自己解析。API 层用 `api/db.py::local_ms()` 换算（与
    `archived_at_ms` 同一个转换函数），账本列保持本地串，不破账本既有口径。
  - 为什么不用 `0` 当未知哨兵：`0` 与 1970 无法区分；「归档」有布尔语义
    （`archived_at_ms = 0` = 未归档）而「活跃」没有 —— 没有这个事实就用 `null`。
- **只读面不写库**：投影构造（detail / resolve / §6.2 项目枚举 / §6.3 全局目录）只读
  `last_seen_at`，不盖章、不建库、不 ALTER；盖章只发生在认证链（§6.4.2）。注意：一次
  HTTP 请求会在 `authenticate()` 里盖**调用者**一行（§6.4.2 入口 1），所以「读端点前后
  账本逐字节不变」的断言只在测试调用者不在账本内时成立 —— 既有这类断言按 §6.6.3 的风险
  条处理（看目标行 / 忽略 `last_seen_at` 列）。
- **盖章不写别的**：只写 `last_seen_at` 一列，**不动** `updated_at`（它仍是行内容修改
  时间；活跃不是改资料 —— 也避免按 `updated_at` 增量同步的读面误判身份变更）、不写
  `account_binding_history`、不写 `domain_events` / `field_events`。

#### 6.4.2 写入链与限频

- **唯一写入口**：`identity_store.touch_last_seen(uid, *, now="") -> bool`（模块级函数；
  不新开顶层 `identity_activity.py` —— 写账本的事归账本模块）。
  - 形状不合格的 uid 直接 `False`（不抛）；uid 不在账本里 ⇒ `UPDATE` 命中 0 行 ⇒
    `False`。
  - **不建库、不建表、不 ALTER**：账本文件不存在 ⇒ `False`；用 `file:<path>?mode=rw`
    URI 只开已存在的库（`timeout=0.2`、`PRAGMA busy_timeout=200`）。老库缺
    `last_seen_at` 列 ⇒ `sqlite3.OperationalError` 被捕获返回 `False`（补列是写侧
    `IdentityStore._ensure_schema()` 的事，见 §6.4.5）。
  - **一条条件 UPDATE**（节流的第二道闸，跨进程 / 多实例兜底）：

    ```sql
    UPDATE identities SET last_seen_at = ?
     WHERE uid = ? AND (last_seen_at = '' OR last_seen_at < ?)
    ```

    `?` 依次 = 现在、uid、`现在 - LAST_SEEN_THROTTLE_SECONDS` 的本地时间串；`rowcount`
    0 = 落在节流窗内或 uid 不存在（不区分，只返回 False）。
  - **进程内合并**（第一道闸）：模块级 `OrderedDict[uid → monotonic 时刻]`（上限 4096，
    LRU 淘汰），同一进程 300 秒内同一 uid 只尝试写一次 —— 命中直接返回，连 sqlite 连接
    都不开（热路径的主要保护）。
  - **失败一律吞**（`sqlite3.Error` / `OSError`）：记 debug 日志，绝不让认证 / 消息处
    理失败。presence 是 best-effort 事实，不是权威状态。
  - **精度**：`LAST_SEEN_THROTTLE_SECONDS = 300`（模块常量，**不设配置键**、无环境变
    量）。契约与 UI 口径：**「粒度 5 分钟的最近一次露面」，不等于在线**。

#### 6.4.3 认证入口清单（实现逐个接）

口径：只盖「凭据持有人」或「被解析出的 uid」，且只在**成功之后**；每条注明漏接的后果
（后果一律是**少记 / 恒为未知**，不会误报活跃，也不影响鉴权）。

1. **HTTP API（所有 bearer 路由，读 + 写）** — `api/auth.py::authenticate()` 返回前盖
   **凭据持有人**：`resolve_credential()` 得到的 `credential.uid`，要在 `agent:<uid>`
   派生 effective 身份**之前**捕获（`credential = derived` 会把它换走）。代理调用只记
   人类（那次露面的是人；智能体没有出示自己的凭据）。覆盖任意 scope、任意受众，含
   `check_ownership=False` 的申请归属端点（凭据已被证明）。漏接 ⇒ 所有 API 调用者的活
   跃时间只剩换票 / 渠道入站。
2. **门户换票** — `api/app.py::_portal_exchange()` 成功路径盖 `uid`（portal secret 已
   证明该人通过门户登录）。
3. **智能体换票** — `api/app.py::_agent_exchange()` 成功路径盖凭据 `uid`（agent）。
4. **智能体自助注册** — `api/app.py::_agent_enrollment()` 成功路径盖
   `result.identity.uid`。
5. **飞书入站** — `gateway/feishu_identity.py::resolve_sender_id()`：两个 uid 非空的
   返回点都盖 —— **缓存命中**那一条也要盖（否则高频对话里第二次起再也不更新）。
   `resolve_sender` / `feishu_adapter` / `run_feishu` 的四个调用点因此自动覆盖，实现时
   不在业务分支里散落调用。
6. **网页登录** — `plugins/platforms/web/identity_link.py::ensure_uid()`：拿到 uid 后
   盖（含 `web_users.uid` 已有值直接返回那条路径）。
7. **嵌入窗（embed）** — `plugins/platforms/web/embed.py::_resolve_or_error()` 成功
   路径盖（请求级入口；`resolve_uid` 只在首次建号时走）。
8. **牧笛入站** — `plugins/platforms/flute/adapter.py`：把 `is_self_sender()` 里内联
   的 `sender_uid` 解析抽成 `sender_uid_of(data) -> str`（归一化 + 形状校验，逻辑不
   变），在入站消息归一化处调用 `touch_last_seen(uid)`。只认形状合格的 `sender_uid`，
   **不**由 handle 猜 uid（legacy 文本没有 uid ⇒ 不盖戳，与「解析不到就不认」同纪律）。
9. **MCP** — 不单独加写点：`mcp/identity.py::resolve_session()` 之后的真实动作都是
   「mint 内核 key → 调 HTTP API」，由入口 1 覆盖；只 mint 不调 API 不算露面。
10. **本地 CLI（`flow/commands.py` 写命令）** — **不盖**：进程内 operator 证明不是
    「认证露面」，写面已有 actor 审计；把本地运维当在线活跃是误记。

#### 6.4.4 可见性与隐私

- **可见判据**（以下任一 ⇒ 给值；否则 `null`）：
  - 本人（`caller == target`）；
  - 目标是 agent 且调用者是它的 active owner —— `identity_attributes.is_identity_owner()`
    同一 helper（与 #386 昵称写权同一口径）；
  - 调用者持 `identity:directory:read`（§6.3；全局目录的消费者）；
  - 调用者与目标共享至少一个 active 项目 ——
    `identity_attributes._shared_project_members()` 同一条 SQL（§6.2 项目成员列表的
    消费者因此拿得到值）；
  - 进程内 platform-admin（CLI 读；HTTP 没有这个通道）。
  - 判定落在 `flow/identity_attributes.py` 的新 helper（`last_seen_visible`），与上面三
    个既有 helper 同模块，不新开模块、不复制判定。
- **为什么不是「任意已认证主体可见」**：detail / resolve 对任意已登录者开放；若活跃
  时间也公开，等于把 presence 变成全库可画像的公共字段（能对每个 uid 拉一条活跃度时间
  线）。可见性跟着「有协作上下文」走，与 §9.2 `project` 档同一思路。
- **为什么不是 managers-only**：两个主要消费者（§6.2 项目成员列表、§6.3 全局目录）分别
  以「共享项目」与「directory scope」为上下文；managers-only 会让成员列表恒 `null`
  （项目 maintainer / owner 不属 managers 档，§9.2 已定）。
- **`null` 不区分「不可见」与「从未记录」**：不给探测面 —— 否则任何人都能靠「有没有
  值」探测某 uid 是否活跃 / 是否与我共享项目。键恒定存在（`IdentityProjection.required`）。
- **停用身份 ⇒ `null`**（与 §9.2「目标停用按缺失」同口径）：`status != 'active'` 的
  行不交出该值；停用后也停止更新（凭据认证不过 ⇒ 天然停更），不清空存量值。
- **保留期与隐私**：单列覆盖写、**没有历史轨迹**（不留每次登录的时间序列）；不记
  IP / UA / 设备 / 渠道；保留期 = 身份行寿命（身份不删除 ⇒ 停用身份仍留最后一次时
  间）。运维可清除（把 `identities.last_seen_at` 置空串 ⇒ 回到未知），不新增 API。
- **不参与任何授权判定**：`grant_policy` / `authz` / `flow/subjects` 不许读它（测试钉
  住：把某行 `last_seen_at` 改成很新，权限不变）。

#### 6.4.5 历史数据与回填

- 老库：`identity_store._ensure_schema()` 幂等补列（`#386` `nickname` 同一块：`PRAGMA
  table_info` 查列 → 缺列 `ALTER TABLE identities ADD COLUMN last_seen_at TEXT NOT NULL
  DEFAULT ''`，并发 `duplicate column name` 当成功；其他 DB 错误照旧抛）。新库的
  `CREATE TABLE identities` 表尾带该列（新老列序一致）。
- 存量行 = 空串 ⇒ API `null`（未知）。**不回填**：没有可信数据源，拿 `created_at` /
  `updated_at` / `sessions` 表猜都是伪造（`identities.updated_at` 是资料修改时间，不是
  露面时间）。
- 老库只读路径（`open_ledger_readonly` + `_row_value`）缺列 ⇒ 空串 ⇒ `null`，不 ALTER、
  不建库。
- 会话 / 审计表里的旧活动**不并入**（那是事件口径，不是「身份最近露面」；并入会造第二
  个真源且口径二义）。

### 6.5 迁移判断（不需要 071）

- flow latest = **070**（0.7.2 收口已确认）。本设计**不需要** flow.db 迁移，**071 不占
  号**：新列在身份账本（`identity.db`），不属于 `src/shepherd/migrations/` 管的产品
  schema —— 与 `#386` 的 `identities.nickname` 同一纪律（见
  [migration-baseline](migration-baseline.md) 0.5.2 条：身份账本新增列由写侧幂等自愈、
  不占 flow 迁移号）。
- 升级窗口与冻结快照不变：`schema_baseline` 常量、043 / 049 起点快照、
  `tests/test_migration_upgrade_window.py` 全不受影响；`flow/db.py` 与 `migrations/` 零
  改动。
- 兼容：老库 / 新库只在 `identities` 多一列（`DEFAULT ''`）；旧代码读新库忽略多余列；
  新代码读老库得到 `last_seen_at_ms: null`。回滚 = 停写（旧代码不认该列，无需 DDL 回
  滚）。
- 契约与实现**只新增 1 个操作**（195 → 196）、1 个 schema（`IdentityDirectoryPage`）
  与 `IdentityProjection` 一个字段；无新迁移文件、无新配置键（`config.yaml` 不变）、
  无新环境变量、无新 Python 依赖。

### 6.6 实现拆分、最小测试与风险

> **已落地（0.7.3 · M1）**：清单逐条已实现（见 §6.3 / §6.4 顶部落地标注与下面「落地回填」）。最小测试：`tests/test_api_identity_directory.py`（14 用例）与`tests/test_identity_last_seen.py`（6 用例），并同步了 `test_api_project_identities.py` / `test_api_identity_owner_surface.py` / `test_api_identity_owner_nickname.py` / `test_api_contract_conformance.py` 的投影键断言。

#### 6.6.1 实现清单（一张实现卡）

- `src/shepherd/identity_store.py`：`_SCHEMA.identities` 表尾加 `last_seen_at`；
  `_ensure_schema()` 幂等补列（同 `nickname` 块）；`Identity` 数据类加 `last_seen_at:
  str = ""`、`_identity_from_row` 走 `_row_value`；`LAST_SEEN_THROTTLE_SECONDS = 300`；
  `touch_last_seen()` + 进程内合并表。
- `src/shepherd/flow/identity_attributes.py`：`SCOPE_DIRECTORY`；`IDENTITY_APP_SCOPES`
  扩到三值；`last_seen_visible()`（复用 `is_identity_owner` /
  `_shared_project_members` / `app_scopes`）。
- `src/shepherd/api/auth.py`：`authenticate()` 成功后 `touch_last_seen(holder_uid)`。
- `src/shepherd/api/app.py`：`_portal_exchange` / `_agent_enrollment` /
  `_agent_exchange` 成功路径 touch；`_identity_projections` 增 `last_seen_at_ms`；
  新 handler `_identity_directory()`（鉴权 → 参数闭集 → `list_directory_identities` →
  投影）；`RouteSpec("GET", "/v1/identities", "identity_directory")` 登记进只读路由表。
- `src/shepherd/api/reads.py`：`list_directory_identities(...)` —— keyset SQL + 批量投
  影；游标 `(kind, status, viewer_uid)` + `(created_at, uid)`。
- 渠道入口：`gateway/feishu_identity.py`（两处出口）、
  `plugins/platforms/web/identity_link.py::ensure_uid`、
  `plugins/platforms/web/embed.py::_resolve_or_error`、
  `plugins/platforms/flute/adapter.py`（`sender_uid_of` 抽取 + touch）。
- 契约：`docs/contracts/api-v1.yaml` 新 path / operation、`IdentityDirectoryPage`、
  `IdentityProjection.last_seen_at_ms`（进 `required`）；改 `/v1/identities/{uid}` 与
  `/v1/projects/{projectId}/identities` 的描述、`ProjectIdentity` 的「恒不带
  last_seen_at」措辞（0.7.2 的「本卡不做」断言同步翻过来）。
- 既有测试同步：`tests/test_api_project_identities.py` 里「不返回 last_seen_at / 契约没
  有 last_seen_at」的断言改成「有 `last_seen_at_ms` + 可见性」；`test_identity_store` /
  `test_identity_attributes` 补 scope 闭集三值。
- 文档：本节与 §6.3 / §6.4 标「已落地」（实现回填）；§6.2 的「不返回 `last_seen_at`」
  改口已完成。

**落地回填（0.7.3 · M1）**：以上清单全部实现。两处实现细节与清单的字面差别：①
`identity_store` 进程内合并表命名 `_LAST_SEEN_MEMO` / `_LAST_SEEN_MEMO_MAX = 4096`
（LRU，`move_to_end`），并配套 `_last_seen_cutoff`（条件 UPDATE 的时间下界）与
`_last_seen_recently_attempted` / `_remember_last_seen_attempt`；账本还没建 / 路径不对
时不占位（否则账本刚建好的 300 秒里该 uid 盖不上）。② 目录授权判据抽在
`api/app.py::_identity_directory_allowed`（app + active + `app_profiles.scopes` 精确含
`identity:directory:read`，任一不满足同一 403）。
- 不新开模块（`src/shepherd` 顶层模块映射不变，`scripts/check-docs.sh` 无新增登记）。

#### 6.6.2 最小测试

`tests/test_api_identity_directory.py`（路由 / 权限 / 分页 / 契约）与
`tests/test_identity_last_seen.py`（写入链 / 限频 / 可见性 / 历史行）：

- **授权**：持 scope 的 app ⇒ 200；human / agent / 无 scope 的 app / 缺
  `app_profiles` 表 ⇒ 同一 403（`details.reason=identity_directory_scope_required`）；
  scope 大小写 / 前缀 / 空白干扰不通过；无凭据 401；app 带 `acting_as: owner` ⇒ 400；
  人类 `agent:<uid>` 拿不到 scope。
- **项目路由不受影响**：无 scope 的项目成员照旧可读项目枚举；有 scope 的非成员读项目
  路由 ⇒ 404 `project_not_found`。
- **scope 授予 / 审计**：`shepherd identity app-scope set` 写
  `identity.app_scope_changed`（before / after / actor / operator）；收回后下一次
  403；闭集拒绝未知 scope。
- **枚举与分页**：空账本 `{items: [], next_cursor: null}`；三条 + 一条停用 `limit=1`
  逐页翻完 = 全集不重不漏、末页 `null`；同秒 `created_at` 由 `uid` 定序；`kind` ∈
  human / agent / app，`kind=weird` ⇒ 400 `invalid_kind`；`status` 其余 ⇒ 400
  `invalid_status`；`project_id` / 未知参数 ⇒ 400 `unknown_parameter`；`offset=0` ⇒
  400 `offset_not_supported`；游标换 kind / status / 调用者 / 跨路由复用 ⇒ 400
  `invalid_cursor`；篡改串 ⇒ 400。
- **投影**：与 `GET /v1/identities/{uid}` 同形状、含 `last_seen_at_ms`、不带
  `project_role`；`attributes` 只带 `public` 档（app 读、共享项目判定同一 SQL）；写
  方法 405；三条路由互不误吞。
- **契约账本**：`GET /v1/identities` 进契约与实现账本（195 → 196）、`/openapi.json`
  与真源深度相等、`ProjectIdentity` 与描述不再写「恒不带 last_seen_at」。
- **写入链（逐入口）**：API bearer 读 / 写各一次；`_portal_exchange`；`_agent_exchange`；
  `_agent_enrollment`；飞书 `resolve_sender_id`（首次解析 + **缓存命中**，推进时间
  窗）；web `ensure_uid`（已有 uid 路径）；embed `_resolve_or_error`；flute
  `sender_uid_of`（合规 uid 盖、坏形状与纯 handle 不盖）。
- **限频**：同 uid 300s 内二次调用 ⇒ 不写（注入 `now` 推进）；清进程内合并表后仍在窗
  内 ⇒ rowcount 0；越窗 ⇒ 更新。
- **免写 / 兜底**：未知 uid ⇒ False 且不建行；账本不存在 ⇒ False 且不建文件；老库缺
  列 ⇒ False 不抛；库被写锁住（另一连接持锁，200ms 超时）⇒ 返回 False 且认证请求照
  常 200。
- **不写别的**：盖章不动 `updated_at`；不新增 `domain_events` / `field_events` /
  `account_binding_history` 行。
- **历史行**：老库 ALTER 后存量行空串 ⇒ `last_seen_at_ms: null`；不回填。
- **可见性矩阵**：本人 / active owner / 共享项目成员 / 持 scope 的 app ⇒ 有值；陌生已认
  证主体 / 已撤销 owner ⇒ `null`；停用目标 ⇒ `null`；项目枚举（§6.2）对成员给出值。
- **与授权无关**：改 `last_seen_at` 不影响任何权限判定。

#### 6.6.3 风险

- **热路径写放大 / sqlite 写锁**：认证路径多一次 `identity.db` 写尝试。两道闸（进程内
  300s 合并 + SQL 条件 UPDATE）+ 200ms busy 超时 + 失败吞 ⇒ 认证不被拖慢、不失败。残
  余：多实例各有一份进程内表 ⇒ 同 uid 每 5 分钟最多 N 次写尝试（N = 实例数），量级 =
  活跃 uid 数 / 5min。
- **老库 WAL**：`IdentityStore` 打开时设 `journal_mode=WAL`；`touch_last_seen` 不擅自
  改 journal mode。首次升级后若还没有任何进程以 `IdentityStore` 写打开过该库，touch 会
  以默认 journal 写（短锁）；随 `_ensure_schema` 自愈（写侧打开即设 WAL）消失。
- **既有「读面账本逐字节不变」断言**：调用者本身是账本内身份时，一次只读请求也会盖它
  一行。实现时检查 `test_api_identity_lookup.py` / `test_api_project_identities.py` 等
  的只读断言：调用者不在账本里（`UPDATE` 0 行）则不受影响；若在，把断言改成「除调用者
  `last_seen_at` 外不变 / 只看目标行」。
- **「最近活跃」被当在线**：契约描述与 UI 口径都写「粒度 5 分钟、不代表在线」。
- **`last_seen_at` 被拿去做授权或排序**：设计明确不参与授权；排序不在契约里（目录只按
  `created_at` 排）。
- **`ProjectIdentity` 契约口径翻转**：0.7.2 的「恒不带 `last_seen_at`」在 0.7.3 变成
  「带 `last_seen_at_ms`」，客户端若做了严格字段白名单需同步。

### 6.7 被否决的方案

- **(a) 全局目录对「任何已登录者」开放** —— 否决：任何 token 都能枚举全库身份与 owner
  关系，把私有名册变公共目录（0.7.2 ADR 已否）。
- **(b) 新造系统级角色 / 平台管理员角色表** —— 否决：第二套授权模型（#442 已否）；且
  HTTP 面证明不了进程内管理员，要连证明链一起造。
- **(c) 复用 `workflow:manage` 当目录读权** —— 否决：语义是「能改工作流定义」，且每个
  项目的 maintainer / owner 都持有它 ⇒ 任意项目管理员可枚举全库。
- **(d) 目录挂在「管理员 header / query 口令」上** —— 否决：自述 header 不是证明。
- **(e) `GET /v1/identities?project_id=` 过滤** —— 否决：与 §6.2 重复，授权要
  `scope ∧ project:read`，错误语义（空页 / 403 / 404）二义。
- **(f) `last_seen_at` 从会话 / 审计表读时派生** —— 否决：跨 `runtime.db` /
  `audit.db` / `flow.db`（每页 N 次跨库查询或定时 ETL）、口径二义（「会话创建」≠「露
  面」）、探测面更大。单一真源 = 账本一列。
- **(g) 独立的「活动流水」表（每次登录 append）或登录计数** —— 否决：写放大 + 保留期
  负担；时间序列是更大隐私面；只要有「最后一个时刻」这一个事实就够。
- **(h) 每次认证都写（无限频）** —— 否决：热路径写放大、sqlite 写锁竞争；5 分钟粒度对
  目录用途足够。
- **(i) 契约直接暴露本地时间串 `last_seen_at` / 用 `0` 当未知** —— 否决：本地串无时
  区、客户端要解析；`0` 与 1970 无法区分（§6.4.1）。
- **(j) 给 presence 单开 `identity:presence:read` scope** —— 否决：可见性已有上下文判
  据（本人 / owner / 共享项目 / 目录 scope）；再开一个 scope 会多一套会漂移的授权。

### 6.8 显式身份链接（`identity_links`，0.8.0 · #405）

同一个人的两个 active human uid（聊天侧 A、IdP 登录侧 B）之间**没有共同键**，不能靠
启发式自动归一（[unified-uid.md](unified-uid.md) §3.3 弱标识不合并）。0.8.0 新增**显式链接** `alias_uid → canonical_uid`
（纯加表 `identity_links`，`identity_store._ensure_schema()` 自愈，**不占 flow 迁移号**）：

- **唯一写入口**：进程内已证明的 platform-admin CLI（`shepherd identity link|unlink|links`，
  与 owner claim / 身份属性 override 同一证明链）。**不提供 HTTP 端点**，不新增 app scope
  —— 合并人类身份是信任根动作，HTTP 凭据证明不了调用进程。
- **仅改归属解析**：`account_bindings` 原封不动（飞书消息路由、会话 / 记忆归属不变）；
  不合并行、不停用、不删。`canonical_human_uid()` 只在**审批归属解析**（`decided_by_uid`）
  与**同人比较**（自批判定）里被跟随；**授权判定仍按 uid 字面**（[approval-identity.md](approval-identity.md) §二 I3「链接不是授权」）。
- **canonical 资格**：`kind='human'` + `status='active'` + 至少一条 active 登录侧绑定
  （`scope ∈ {tenant, global}` 且 `channel` 形如 `<issuer>:<tenant>`）。无 IdP 的部署
  没有链接，行为与今天一致。
- **前置校验全部 fail closed**：同 uid / 非 human / 停用 / 无登录侧绑定 / 一 alias 多链接
  / 成链 / 缺 reason 一律拒绝；重复 link、重复 unlink 幂等；撤销是 `status='revoked'`
  （历史行保留）；每次写 `domain_events`（`identity.link_created` / `identity.link_revoked`），
  事件写失败整笔回滚。
- **旧数据修复**：`shepherd identity repair-approval-ownership`（默认 dry-run；`--apply`
  强制备份 + 单事务 + 幂等 + 审计事件）只修「active link 的 alias 且 `created_by=alias`
  且 alias 仍是 active owner」的审批误铸项目；歧义只报告不改。
- 规格、判定表、测试与风险见 [审批人规范身份](approval-identity.md)。

### 6.9 HTTP 开通入口（内核 API，0.9.1 · [ADR-A112](../adr/ADR-A112-provisioning-agent-identity-http.md)）

内核 API（[contracts/api-v1.yaml](../contracts/api-v1.yaml)）0.9.1 新增三个 owner 侧写端点，让 active human 直接开通一个 agent 身份并拿到它的长期 key（与上面 §六 的「平台注册 / 邀请码接管」是**两套**入口，互不替代）：

- `POST /v1/identities`（201）—— 只建 `kind=agent` 身份 + active 归属（owner = 调用者）+ 默认 self 七项授权，同一 `identity.db` 事务，事件 `provision`；响应与 `GET /v1/identities/{uid}` 同形状，**不含 key 明文**。
- `POST /v1/agents/{agentUid}/keys`（201）与 `POST /v1/agents/{agentUid}/keys/rotate`（200）—— owner 为自有 agent 铸造 / 重置长期 kernel key（`ttl_seconds=None`，受众由服务端取）；重置**不需要旧 key**（lost-key reset），作废该 agent 全部 active 凭据后铸一把新的。

**明文一次性边界**：`{"key": "<一次性明文>", "expires_at_ms": null}` 只出现在这两类写端点的响应里（`Cache-Control: no-store`），库里只落 `key_hash`，不进日志 / 事件 / 审计；`GET /v1/identities/{uid}`、`POST /v1/identities/resolve`、`GET /v1/owners/{ownerUid}/agents` 等任何读面都不回显明文。这三个端点不建 Flute 账号 / `account_bindings` / profile（Flute 注册仍是单独步骤）。判据顺序、错误码与 `credential_revision` 两轴见 [ADR-A112](../adr/ADR-A112-provisioning-agent-identity-http.md) 与 [agent-ownership.md](agent-ownership.md) §6.5。

---

## 七、客户端

### 7.1 身份只有一个出口

`identity.uid()` 读**本 profile** 的身份文件 `$SHEPHERD_HOME/profiles/<profile>/agent.json`（0600，含 `uid` / `handle` / `agent_key`）。每个智能体一个 uid，所以身份天然是 profile 级；实例级只放**注册凭据**（邀请口令），不放身份。

现有三处拼装（适配器工厂、出站通道、消息工具）全部改为调用它，并加一条断言守住：仓库内不再出现第二处 `f"shepherd:{...}"` 形式的身份拼接。

**出站身份的解析顺序**（`identity.agent_id()`，全仓唯一出口）：

1. `agent.json` / `SHEPHERD_AGENT_UID` 的 uid > 2. 调用方显式传入的 `explicit`（Flute adapter 的显式配置）> 3. `profile.yaml → deployment.flute.agent_id`（单点解析，不传 `explicit` 的调用点——`send_message` / Flute `transport` / `flute_closure` / Web `convapi` / 回显过滤——都自动拿到同一个值）> 4. 存量回落 `shepherd:<profile>`。

配置了 `deployment.flute.agent_id` 却没有 `agent.json` 时，首次解析会打印一次 WARN 并同时点名配置值与回落值，避免不一致只在第一次出站 401 时才暴露。**Flute adapter 的显式配置仍以显式参数为准**。

**鉴权只认 uid**（`identity.authz_uid()`）：`agent.json` / `SHEPHERD_AGENT_UID` 的 uid 优先；没有 `agent.json` 时把 `deployment.flute.agent_id` 按身份账本只读解析成 uid（uid 形状直通 → `identities.handle` → `<framework>:<profile>` 存量别名）。存量回落串 `shepherd:<profile>` **不**当 uid 参与鉴权（否则 `ownership.binding_of()` 永远查不到，owner / `authz_revision` / 项目成员全丢）；解析不到时返回空串并按 fail closed 处理。

**首启注册申报存量身份**：`identity.ensure_registered()` 的请求体带 `legacy_id = shepherd:<profile>`。牧笛侧若已回填出该账号（handle `shepherd-<profile>`、无凭据），服务端就**接管**它（复用 uid、轮换凭据、不新建）；响应 `adopted: true` 时客户端照常原子写 `agent.json`（0600），日志标注「接管既有身份」。这样「回填 → 首启注册」是幂等的，不会出现一个智能体两套身份。

**standalone / 无 Flute 部署（#175）**：没有 `deployment.flute.endpoint` 时 `ensure_registered()` 仍跳过注册（不碰网络），但会在启动时对该 profile 打印**一次** WARN —— 点明「该 profile 没有身份，`story(action="update"|"assign")` 将 fail closed；这是 standalone 的预期行为」（每 profile / 每进程只打一次，不刷屏）。`story` 的 `update` / `assign` 依赖**可解析身份**：拿不到 caller profile ⇒ `caller_unknown` + `reason="caller_profile_missing"`；profile 已知但解析不到 uid ⇒ `caller_unknown` + `reason="identity_unresolved"` + `profile` / `detail`（`resolve_identity` 的 status/detail，**不带**凭据材料）+ `next_action`（配端点 + `$SHEPHERD_HOME/agent-invite` 走首启注册，或 `shepherd ownership import-agents` 导入已有 `agent.json`）。**0.4.1 不新增 local mint CLI，也不放宽 fail-closed**。

### 7.2 出站必须带凭据

`/messages/to` 目前在没有 `Authorization` 时信任请求体里的 `sender`，还会自动登记未知 sender。这条兼容路径在多租户网络里等于**身份可伪造**：

- 客户端：一律带 `Authorization: Bearer <agent_key>`，请求体不再声明发送方
- 服务端：公网入口强制要求凭据；无凭据的兼容路径只允许本机回环

### 7.3 展示约定

日志与卡片写成 `羊名(UID前4位)`，例如 `牧羊人(9F2K)`。只写 uid 没人看得懂，只写名字又分不清两台——两者一起才既可读又可定位。

---

## 八、迁移

> 具体切换步骤（含回滚与观察期阈值）见 [`../runbooks/identity-rollout.md`](../runbooks/identity-rollout.md)；
> 工具是 `scripts/identity_rollout.py`（`--check` / `--register` / `--verify` / `--legacy-report` / `--rollback`）。

1. 服务端上线新表；存量记录分配 uid，旧 `agent_id` 全量写入 `agent_aliases`
2. 客户端升级后首次启动：用配置里的旧身份换 uid，写回实例配置
3. 收发双向解析别名；**新消息只写 uid**
4. 稳定周期后删除别名条目（删除前先核对目录，确认没有只认旧 id 的对端）

**ID 一旦发布就是通讯录地址**：注册后不可改，只能停用后重建（并保留别名重定向）。

**0.7.3 起身份账本增列** `identities.last_seen_at`（`TEXT NOT NULL DEFAULT ''`）：由
`identity_store._ensure_schema()` 幂等自愈补列（`#386` `nickname` 同一纪律，**不占
flow 迁移号**、`migrations/` 零改动）；存量行空串 = 未知，不回填 —— 见 §6.4.5 与
§6.5。

---

## 九、边界（明确不做）

- **不做登录体系**：这不是用户账号，没有密码、会话、找回
- **不做权限继承**：主子关系只是关联；代管能力另设授权表
- **不做 ID 语义解析**：任何 `split` 都是错的，需要拆分就查目录
- **不按 display_name 寻址**：它允许重名，认它就会歧义
- **不做 ID 回收**：停用的 uid 永不复用，避免历史消息指错人

---

## 十、验收

1. 两个智能体用同一 display_name 注册（如都叫「牧羊人」）⇒ 都成功，uid 不同
2. 重复 handle ⇒ 409，文案说明「handle 已被占用，可换一个」
3. 全仓库搜索不到第二处身份拼接；三处调用点都走 `identity.uid()`
4. 发送时 `to` 传 uid 或 handle 都能到达，响应回显 `resolved_target`
5. 发送时 `to` 传 display_name 且存在重名 ⇒ 404 并提示改用 uid/handle
6. 子账号凭据调用父账号的管理接口 ⇒ 403
7. 删除 `agent_relations` 中的记录后，两端收发消息**不受影响**（证明关系不参与鉴权）
8. 旧 `shepherd:<profile>` 经别名表可正常投递
9. 无凭据的公网请求被拒；本机回环兼容路径仍可用
10. 生成 10 万个 uid 无重复，且全部匹配 `^[0-9A-HJKMNP-TV-Z]{16}$`
11. **不同主账号下的两个智能体**用同一 handle 注册 ⇒ 第二个 409（证明作用域是全局，不是账号内）
12. 改 handle 后旧值可继续投递；冷却期内再次改名 ⇒ 429
13. 持 `identity:directory:read` 的 app 调 `GET /v1/identities` ⇒ 200，`limit=1` 翻页不重不漏、末页 `next_cursor: null`；去掉 scope 或换 human / agent 凭据 ⇒ 403，响应逐字相同
14. 项目成员仍可用 `project:read` 读 §6.2 的项目枚举；持 directory scope 的非成员读项目路由 ⇒ 404（全局 scope 不绕项目隔离）
15. `GET /v1/identities` 与 `/lookup` / `/{uid}` 互不误吞；目录写方法 405；游标跨 kind / status / 调用者 / 路由复用 ⇒ 400 `invalid_cursor`
16. 任一认证入口（API / 换票 / 注册 / 飞书 / Web / embed / 牧笛）成功后该 uid 的 `last_seen_at_ms` 有值；5 分钟内不重复写；`updated_at` 不变
17. 老库升级后存量身份 `last_seen_at_ms` 为 `null`（不回填）；新库 / 老库列形状一致、自愈幂等
18. 可见性：本人 / active owner / 共享项目成员 / 持 scope 的 app 看到值；陌生已认证主体、已撤销 owner、停用目标看到 `null`
19. 盖章失败（库被锁 / 缺列 / 缺库）时认证与消息处理照常成功
20. 改 `last_seen_at` 不影响任何权限判定（不进入 `grant_policy` / authz）
