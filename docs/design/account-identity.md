# 账号、实例与智能体身份

> 跨机器联网时，「我是谁」必须唯一、可读、可迁移。本文定义**部署账号**、**profile** 与 **agent_id** 的组成规则，以及注册、兼容与迁移的边界。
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

## 二、模型

三层，职责互不重叠：

- **账号（account）** —— 一次**部署**的注册单元（一台机器 / 一套实例），全局唯一。
  它不是登录账号，不承载密码与会话；它是身份命名空间 + 密钥归属。
- **profile** —— 账号内的智能体身份（管理员、各职能智能体），一个账号下可有多个。
- **agent_id** —— 对端寻址用的字符串，规则固定：`<profile>.<account>`。

示例：

```
账号 acct-a：profile=admin → agent_id = admin.acct-a
账号 acct-b：profile=admin → agent_id = admin.acct-b
```

两台都用 `admin`，但 agent_id 不同；显示名由 `显示名 · 账号` 组成，也不撞。

```
账号 ──< profile ──< agent_id
  │                       │
  └─ 账号密钥              └─ 智能体令牌
```

**为什么把账号放在 profile 前**：账号是部署边界，profile 是部署内的角色。反过来写（`acct-a.admin`）会让「按账号前缀批量匹配」变得容易误伤——现有对端匹配逻辑大量按 `前缀:` 或首段判断。

### 2.1 标识字符集（否则「点」会把 id 变成歧义串）

`<profile>.<account>` 只有在**两段都不含分隔符**时才可反解。否则会同时出现两类故障：

- **拆错**：`a.b.c` 既可能是 profile=`a` + account=`b.c`，也可能是 profile=`a.b` + account=`c`
- **碰撞**：profile=`a` + account=`b.c` 与 profile=`a.b` + account=`c` 生成同一个 id，且两对都合法

因此对两段都做字符集约束（服务端 400，客户端预校验）：

```
profile    ^[a-z0-9][a-z0-9-]{1,31}$
account    ^[a-z0-9][a-z0-9-]{1,31}$
```

- 不含 `.`（分隔符）、不含 `:`（框架命名空间）、不含大写与空格
- 带点、带大写、带中文的写法**只能作显示名或别名**，不进 id
- 例：账号显示名为 `acme.com`，其 `account_id` 是 `acme-com`；`agent_id` 仍是 `admin.acme-com`

### 2.2 id 只生成，不反解

注册表同时存 `account_id` 与 `profile` 两列，`agent_id` 是**派生值**：

- 生成：`f"{profile}.{account_id}"`
- 需要拆分（展示、审计、路由兜底）⇒ **查目录**，不做字符串反解
- 唯一允许的字符串解析是兼容旧写法：无 `.` 时按 `shepherd:<profile>` 处理

这条纪律的作用：即使将来放宽字符集，解析逻辑也不会成为数据正确性的单点。

### 2.3 第一期不引入 uid 映射

另一种做法是给账号发一个不可变内部号（`acct_7f3a2c`），人类名另存 handle（类似「数字 ID + 用户名」）。它能同时支持改名与带点的账号名，但代价是：通讯录里全是不可读的号，排查问题时得再查一层。

本期不做，理由：

- 账号名一旦发布就是通讯录地址，本来就不该改
- 带点的账号名用「显示名 + `-` 替换」已经足够（`acme.com` → `acme-com`）
- 少一层映射，就少一处不一致

**触发引入 uid 的条件**（任一成立再上）：需要「改名不改 id」；或确有账号名必须保留点/大写且不能被规范化。

届时映射关系是 `account_uid ↔ account_handle`，与现有 `flute_agent_aliases`（旧 id 迁移）**不是同一张表**，不要混用。

---

## 三、唯一性由谁保证

由**注册中心**（牧笛）保证，不靠命名约定：

- `agent_id` 主键唯一
- `(account, profile)` 组合唯一
- `display_name` 唯一
- 冲突一律 409，**不做静默覆盖**（静默覆盖会让两台机器互相顶掉，故障极难定位）

---

## 四、服务端结构

```
accounts(
  account_id   TEXT PRIMARY KEY,
  display      TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'active',   -- active | suspended
  created_at   TEXT
)

account_keys(
  account_id   TEXT NOT NULL,
  key_hash     TEXT NOT NULL,      -- 只存哈希
  label        TEXT,               -- 「首次注册」「轮换 2026-11」
  created_at   TEXT
)

flute_agents(
  agent_id     TEXT PRIMARY KEY,   -- <profile>.<account>
  account_id   TEXT NOT NULL,
  profile      TEXT NOT NULL,
  display_name TEXT NOT NULL UNIQUE,
  framework    TEXT,
  flute_token  TEXT NOT NULL UNIQUE,
  created_at   TEXT,
  UNIQUE(account_id, profile)
)

flute_agent_aliases(
  old_id   TEXT PRIMARY KEY,       -- 迁移期的旧写法
  agent_id TEXT NOT NULL,
  note     TEXT
)
```

迁移时存量记录：

- `account_id = 'legacy'`、`profile = 'legacy'`
- `agent_id` 保持原值不变（不得回填改写，否则历史消息的归属会错）

---

## 五、API

**建账号**（平台管理员或邀请码）

```
POST /api/v1/accounts
{ "account_id": "acct-a", "display": "示例部署 A" }
→ 201 { "account_id": "acct-a", "account_key": "<一次性明文>" }
```

**账号内注册智能体**（用账号密钥，不再使用全局管理员令牌）

```
POST /api/v1/accounts/self/agents
Authorization: Bearer <account_key>
{ "profile": "admin", "display_name": "示例部署 A · 管理员", "framework": "shepherd" }
→ 201 { "agent_id": "admin.acct-a", "flute_token": "flute_..." }
```

**目录**

```
GET /api/v1/agents
→ [{ "agent_id": "admin.acct-a", "account_id": "acct-a", "profile": "admin", ... }]
```

**寻址兼容**

`/messages/to` 的 `to` 字段先按 `agent_id` 查，查不到再按 `display_name`，最后查别名表。
别名命中即转发到新 id，并在响应里回显 `resolved_agent_id`，便于调用方更新。

---

## 六、客户端

### 6.1 账号属于实例，不属于 profile

配置放在实例级（`$SHEPHERD_HOME/shared.yaml` 或安装清单），不要放进单个 profile：

```yaml
account: acct-a
```

理由：账号是部署身份，所有 profile 共享；放进 profile 会出现同一台机器两个账号。

### 6.2 身份只有一个出口

新增 `identity.agent_id(profile, account)`：

- `account` 存在 ⇒ `<profile>.<account>`
- `account` 缺失 ⇒ 回落 `shepherd:<profile>`（兼容存量部署）

**所有拼装点必须走它**，现有三处硬编码（适配器工厂、出站通道、消息工具）全部改为调用该函数。改完用一条断言守住：全仓库搜不到第二处 `f"shepherd:{...profile...}"`。

### 6.3 出站必须带令牌

`/messages/to` 在无 `Authorization` 时信任请求体里的 `sender`，并会对未知 sender 自动登记。这条兼容路径在多租户网络里等于**身份可伪造**。

- 客户端：出站一律带 `Authorization: Bearer <flute_token>`，发送体不再声明 `sender`
- 服务端：公网入口强制要求令牌；无令牌的兼容路径只允许本机回环

---

## 七、兼容与迁移

1. 服务端先上线（新增表 + 别名表，存量记 `legacy`，行为不变）
2. 客户端上线后，实例逐步配置 `account`，新注册的智能体使用新 id
3. 旧 id 写入别名表，收发双向解析
4. 观察一个稳定周期后再删别名（删之前先确认目录里没有只认旧 id 的对端）

**地址一旦发布就是通讯录**：改 id 的代价远高于改 profile 名，账号名要在注册时就定对。

---

## 八、边界（明确不做）

- **不做登录体系**：账号不是用户账号，没有密码、会话、找回流程
- **不做跨账号联邦/路由**：跨账号通信仍走点对点投递，账号只是命名空间
- **不做自动改名**：改名会破坏通讯录，只允许新建账号
- **不做按账号广播**：广播语义留给上层业务，注册中心只保证唯一性

---

## 九、验收

1. 两个账号使用同一 profile 名，各自注册成功，agent_id 不同
2. 同账号内重复 profile 注册 ⇒ 409，提示明确
3. 显示名重复 ⇒ 409，不覆盖
4. 配置 `account` 后，注册、发送、目录三处显示的 agent_id 一致
5. 未配置 `account` 的存量部署行为不变（`shepherd:<profile>`）
6. 旧 id 经别名表可正常投递，响应回显 `resolved_agent_id`
7. 无令牌的公网请求被拒；本机回环的兼容路径仍可用
8. 账号名或 profile 含 `.` / 大写 / 空格 ⇒ 注册返回 400，文案指出是哪一段不合法
9. 目录里不存在任何含 `.` 的 `account_id` 或 `profile`（抽查 SQL 可验）
10. 同一字符串不会被两组 `(profile, account)` 生成（构造 `a.b`+`c` 与 `a`+`b.c` 两个请求，第二个必须被字符集校验挡掉）
