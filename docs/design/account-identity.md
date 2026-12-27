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
与外部解析（`GET /v1/identities/lookup`）—— **没有集合枚举**。补的是**项目范围**的枚举，
不是整库目录：`GET /v1/identities`（无项目范围）**不存在**，整库目录需要一个尚不存在的
系统级授权模型，属另一件事。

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
  （`exists:false` 最小投影 + `project_role`）。**不返回** `last_seen_at` —— 内核目前
  也不记录任何「最新认证活动」，加列 + 认证热路径写库是另一件事。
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
