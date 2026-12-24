# 统一身份：内核铸币与渠道绑定

> uid 由框架内核铸造，是全系统唯一的身份键；渠道提供的标识（`open_id`、`union_id`、用户名等）只作为**绑定声明**存在，永远不当主键。
> **面向读者**：接入新渠道、改造入口身份解析、处理跨渠道会话与记忆归属的贡献者。
> **前置阅读**：[智能体身份](account-identity.md)、[会话与记忆](session-and-memory.md)

---

## 一、问题：渠道 ID 不是身份

框架早期把渠道标识直接当成了用户身份。三种典型后果：

1. **同一个人在不同应用里是不同的人**：飞书 `open_id` 是应用内标识，同一个人被多个自建应用看到时得到多个 `open_id`
2. **历史随渠道走**：换应用、换渠道就换键，会话与记忆断链，无法回答「接入前后是不是同一个人」
3. **无法新增渠道**：每接一个渠道就要改一次身份逻辑，入口越改越散

根因是把「**怎么找到这个人**」和「**这个人是谁**」当成了同一件事。

---

## 二、渠道标识的稳定范围

同一个自然人在不同渠道会得到不同的标识，它们的**稳定范围**不同，这决定了它能承担什么职责：

- `global`：跨租户、跨应用稳定（如部分即时通讯平台的用户号、手机号）
- `tenant`：同一租户内跨应用稳定（如飞书的 `union_id`）
- `app`：只在某个应用内稳定（如飞书的 `open_id`、微信 `openid`）
- `local`：只在本实例内有效（如 Web 登录名）

结论：**稳定范围决定职责**。`tenant` / `global` 可以承担身份，`app` / `local` 只能承担路由。

---

## 三、设计原则

### 3.1 单一铸币权

uid 只能有一个生成者：**框架内核**。双铸币必然导致同一个人出现两个号。

- 内核铸号，写入身份账本
- 牧笛（通信层）接受内核带来的 uid，只做登记与校验；接入后不再本地铸号
- 独立运行的通信层可以自铸（没有内核时它只能是真源），首次接入时按「接管或并号」并入

### 3.2 渠道标识只做绑定

任何渠道标识都以 `(channel, claim, external_id) → uid` 的形式存进绑定表：

- 一个渠道标识只能指向一个 uid
- 一个 uid 可以有多条绑定
- 换渠道、换设备、换应用，uid 不变

### 3.3 不可猜

解析失败必须显式失败或进审计表，不得按显示名、昵称、手机号模糊匹配。弱标识（`app` / `local`）之间的合并必须由人确认。

---

## 四、数据模型

### 4.1 身份账本 `identities`

```
uid           TEXT PRIMARY KEY   -- 16 位 Crockford Base32，不可变、不复用
kind          TEXT               -- human | agent
handle        TEXT               -- 人类可读地址；**空是合法状态**（部分唯一索引：
                                 -- 只对非空 handle 生效，第二个无 handle 的身份不会撞唯一）
display_name  TEXT               -- 允许重名，不参与寻址；IdP / enrollment 真源
nickname      TEXT NOT NULL DEFAULT '' -- 用户自选展示名（#386）：独立可变列，允许重名、
                                 -- 不参与寻址；空串 = 未设置 / 已清除
status        TEXT               -- active | disabled
framework     TEXT               -- 该智能体运行的框架（人类为空）
created_at / updated_at
```

**`display_name` 与 `nickname` 的分工（#386）**：`display_name` 仍是 IdP / enrollment 的
真源，**不被用户改名改写**；`nickname` 是用户自选的可变展示名，由本人或 active owner
经 `PATCH /v1/identities/{uid}` 写入（只改这一列 + `updated_at`）。消费语义是
**展示优先 `nickname`，为空回落 `display_name`**；不要把 `display_name` 的来源删掉。
读面（`GET /v1/identities/{uid}` / `POST /v1/identities/resolve`）每项恒带 `nickname`
（`exists:false` 最小投影也给空串）。身份账本没有迁移号：旧库在写侧 `_ensure_schema`
幂等 `ALTER TABLE` 补列，**只读路由不得建库 / 建表 / ALTER**（缺列按空串读）。

**owner 的昵称（#397）**：同一投影还恒带 `owner_nickname`（owner 的
`identities.nickname`，与 `owner_display_name` 同一行、同一次查询取回），让客户端
一次读就能拼出「owner 昵称 + agent 昵称」的标签，不再按 owner 逐个补查
（见 [agent-ownership](agent-ownership.md) §六.1）。取值条件与 `owner_display_name`
逐字相同（active 归属的 agent 才有值，其余空串）；`owner_display_name` 语义不变。

### 4.2 绑定表 `account_bindings`

```
channel       TEXT   -- 渠道名，如 feishu / web / telegram
claim         TEXT   -- 这条标识是什么：union_id / open_id / user_id / username
external_id   TEXT   -- 标识值
uid           TEXT   -- 指向 identities.uid（外键：悬挂绑定写不进来）
scope         TEXT   -- 稳定范围，缺省按 claim 推导（见下）
label         TEXT   -- 备注（人类可读，不参与匹配）
created_by / created_at / updated_at / revoked_at
PRIMARY KEY (channel, claim, external_id)
```

`scope` 由 claim 推导，未登记的 claim 一律按 `app`（最保守：不拿它承担身份）：
`user_id` / `uid` / `phone` / `email` → `global`；`union_id` / `member_id` → `tenant`；
`open_id` / `openid` → `app`；`username` / `login` / `local_id` → `local`
（完整表见 `identity_store.SCOPE_BY_CLAIM`）。显式传 `scope=` 可以覆盖推导值，
但只能在 `global / tenant / app / local` 里取值。

解绑是软删（写 `revoked_at`），不删行：历史消息仍要能追溯当时的归属。

**外部身份提供方的渠道名**：`channel = "<issuer>:<tenant>"`（`external_id = sub`，
`claim` 由入口决定；嵌入窗用 `workbench:<tenant>` + `user_id` + `scope=tenant`）。
issuer 是**登记名**不是 URL，`:` 只做一次分隔 —— 渠道名不会被 issuer 里的冒号切坏。
只读解析入口见 [接入补口](access-and-membership.md) §3.1（`GET /v1/identities/lookup`）：
它只认 `scope ∈ {tenant, global}` 的绑定（`app` / `local` 只能承担路由，见 §二），
同一 `external_id` 挂两个 claim 且指向不同 uid ⇒ 明确拒绝（歧义），不选「第一个匹配」。

### 4.3 未识别审计 `identity_unresolved`

```
channel / claim / external_id / first_seen / last_seen / hits
```

入站解析失败时不丢消息，按匿名来源处理并记一行，运维据此补绑定。

### 4.4 绑定历史 `account_binding_history`

改绑与解绑都要留痕，**存的是那一行的完整旧状态**（不是 `old_uid/new_uid` 两列）：
`(history_id, channel, claim, external_id, uid, scope, label, created_by, created_at,
updated_at, revoked_at, recorded_at, reason)`。

`reason` 只有两种取值：`move`（改绑到另一 uid）/ `unbind`（软删）。绑定表只保留当前归属，
「这条消息当时算谁的」查这张表 —— 否则改绑成功后旧归属就被覆盖掉了。

### 4.5 存量别名 `identity_legacy_aliases`

迁移期把旧身份（`<framework>:<profile>`）映射到 uid：`(framework, profile, uid, created_at, updated_at)`，
主键 `(framework, profile)`。收发双向解析别名，新写入只写 uid；稳定后只读保留，供老对端继续寻址。

### 4.6 邮箱邀请 `identity_invitations` + `identity_invitation_events`

「把人预置进项目」的待办行（`pending → claimed / revoked / expired`）与它的追加审计表。
uid 在导入时就铸好，认领只绑 `sub`；成员资格落在 flow.db，跨库授予由
`identity_invitations.reconcile` 补偿。字段、索引与 D1–D8 决策见
[email-invitations](email-invitations.md) —— 这里不重复，避免两处各写一版。

> 身份账本是一个整体：`identity_store.IdentityStore()` 首次连接即 `CREATE TABLE IF NOT EXISTS`
> 全部建好（纯加法，不 ALTER 任何既有库）。

---

## 五、解析流程

```
渠道事件
  → 适配器取 claims（按稳定范围从强到弱）
  → uid 直通 / handle 匹配（binding_only=True 时整体跳过，见 §六）
  → 逐个 (channel, claim, external_id) 查绑定
  → 命中：返回 uid（matched_by=binding）
  → legacy 别名（<framework>:<profile>）命中：返回 uid（matched_by=legacy_alias）
  → 未命中且 allow_create=True：内核铸 uid → 写 identities → 写绑定 → 返回 uid
  → 未命中且 allow_create=False（**默认**）：返回 None，并写一行 identity_unresolved
  → 解析链任何一步抛错：返回 None 并写 identity_unresolved（绝不把消息丢掉）
```

「未命中要不要铸号」由调用方声明：入口（飞书 / Web 首次登录）传 `allow_create=True`，
离线核对与只读巡检传 `False` —— 否则「查一下这人是谁」会凭空造出身份。

判定顺序固定，命中即停：

1. 输入本身是 uid（形状校验，**不要求账本里已有这一行**：远端智能体的 uid 是合法地址）→ 直通
2. 输入是 handle → `identities.handle`
3. 按渠道申报的 claim 顺序查绑定（强 → 弱）
4. legacy 别名（`<framework>:<profile>`）→ 别名表
5. 皆无 → `None`（`allow_create=True` 时才铸号）

返回值至少包含 `uid`、`matched_by`（`uid` / `handle` / `binding` / `legacy_alias`）、原样的 `channel` 与 `external_id`，便于审计。

---

## 六、渠道接入契约

新增渠道时，适配器只需申报三件事，**内核不改**：

1. **claims**：能提供哪些标识、各自稳定范围
2. **claim 顺序**：哪个最强（身份）、哪个用于回发（路由）
3. **回发方式**：用哪个 claim 值把消息送回

示例：

- 飞书：`union_id(tenant)` + `open_id(app)`；身份用 `union_id`，回发用 `open_id`
- 单 ID 渠道（`global`）：那一个标识同时是身份与路由，只存一条绑定
- Web：`username(local)`；用户名可改可重名，**身份用 uid，用户名只做登录路由**

`local` 级 claim 解析时必须**跳过「uid 直通」与「handle 匹配」两级**（`UIDRes.resolve(binding_only=True)`）：
uid 与 handle 是全局命名空间，一个恰好长得像 uid 的用户名不是某个人的全局地址，
直通等于把登录名当成身份（`web_users.uid` 与 `web/username` 绑定才是归属真源）。

---

## 七、与智能体身份的关系

[account-identity.md](account-identity.md) 定义了智能体的 uid 与 handle；本文把人纳入同一张账本：

- 人与智能体共用同一套铸币规则（长度、字母表、分配者一致），用 `kind` 区分
- 智能体的 uid 仍由注册流程写入本机身份文件；该文件是**凭据快照**，不再是身份真源
- 人对内核而言此前不存在，纳入账本后才有「这个人是谁」的答案

---

## 八、迁移与兼容

迁移分三档，风险从低到高：

1. **账本层（必做）**：建五张表（`identities` / `account_bindings` / `identity_unresolved` /
   `account_binding_history` / `identity_legacy_aliases`），把存量智能体账号导入。纯加法。
   一次到位：`python3 scripts/verify_unified_identity.py --apply`（建表 + 导入 `agent.json` 身份与别名，幂等）
2. **入口层（改代码不动数据）**：入口解析改为「claims → uid」，新写入只写 uid；旧键保留一段双读期
3. **历史数据（暂缓）**：批量改写历史会话与记忆的归属键。归属不明的记录（群会话、智能体之间的对话）不具备「人」的语义，改写等于编造，应先分类再决定

**双读期**：读路径同时接受 uid 与旧渠道键，写路径只写 uid。收敛后再移除旧键。

### 8.1 Web 入口落地（P2-B2）

| 位置 | 内容 |
| --- | --- |
| `web_users.uid` | 纯加法列（`ALTER TABLE ... NOT NULL DEFAULT ''`），存量行留空 |
| 登录 / 首次设置口令 | 解析 uid 并写回：`identity_id` →（OpenAPI）`union_id` → `uid_res.resolve("feishu", [union_id, open_id], allow_create=True)`；拿不到飞书身份才走 `resolve("web", [("username", …)], binding_only=True)`，并 `bind("web", "username", …)` |
| 读路径 | `User.identity_key` = `uid or identity_id`；`accounts list`、`convapi` principal 同口径（双读） |
| 上行 | 入站 `user_id` 只写 uid；旧键（`open_id` / 用户名）放进 `identity_aliases`，只供 `SessionManager.get_or_create` 读历史会话 |
| 失败 | 解析失败一律不挡登录（身份是加值，不是登录前置）；`identity_unresolved` 由 `UIDRes` 记账 |

### 8.2 飞书入口落地（P2-B1）

入口只有一处翻译：`src/shepherd/gateway/feishu_identity.py` 把 `event.sender.sender_id`
变成一条 uid。适配器 / 会话 / 路由 / 记忆只拿结果，不各自解析（否则又是「每处一套判据」）。

| 位置 | 内容 |
| --- | --- |
| `feishu_identity.resolve_sender()` | claims 顺序固定 `union_id → open_id → user_id`；`UIDRes.resolve("feishu", claims, allow_create=True)`；进程内复用一条解析链 + LRU 缓存（同一 sender 每条消息会被 `extract_message` / `extract_user` 各问一次） |
| `feishu_adapter.extract_message` / `extract_user` | `user_id` = uid；`open_id` 只留在回发与 `_display_name` 缓存；旧键进 `InboundMessage.identity_aliases`（**只读**） |
| `SessionManager.get_or_create(legacy_user_ids=…)` | 先按 uid 查绑定 / 活跃会话 / 中断会话，全落空再按旧键查；旧键命中 ⇒ 补一条 uid 绑定，旧键绑定行不动 |
| `AgentRouter._route_shared` | DM 绑定双读：uid 命中不到时按 `identity_aliases` 再查一次（只读），否则老部署的 DM 绑定会静默降级到 `default_profile`（错路由） |
| `run_feishu._process_message` | 身份解析一次，`user_id` 全链路用 uid（Story 焦点 / 命令分支 / 回执）；`_session_story_map` 命中不到 uid 时按旧 `open_id` 键再读 |
| 未识别 | `user_id` 回落 `open_id`（消息照常路由、能回发），`identity_unresolved` 由 `UIDRes` 记账；解析链抛错也只 WARN 回落，绝不丢消息 |
| 回滚开关 | `SHEPHERD_IDENTITY_LEGACY_FEISHU=1` ⇒ 旧行为（身份 = `open_id`，不铸号、不碰账本），无需改代码 |

**写路径只写 uid**：`sessions.user_id` / `memories.user_id`（刻印闸门的 `user_id` 入参）/
`session_bindings.user_id` / `user_bindings.user_id` 一律写 uid；旧键只出现在读路径。

**已知边界**：群聊 @ 提及的 `mentions` 是 `open_id`（事件里没有 `union_id`），
群内按提及选 profile 仍以 `open_id` 查绑定 —— 群成员映射本就不在「人」的语义内（§九），
待群主体模型落地再处理。

**验证**：`tests/test_feishu_identity_claims.py`（14 例：同一 `union_id` 不同 `open_id` ⇒ 同
uid / 只有 `open_id` ⇒ `app` 级绑定 / 缺 claim ⇒ 不崩溃且进 `identity_unresolved` /
会话键与记忆键写 uid / 旧键双读仍命中历史会话与历史路由绑定）。

### 8.3 牧笛侧落地（P2-B3）

通信层（牧笛仓）只做两件事：**认内核带来的 uid**（注册接管，占用回 409），
以及把「外部标识 → uid」的映射落到自己的绑定表。绑定行按 `(channel, claim, external_id)`
唯一，`claim` / `scope` 列与内核同口径。

| 位置 | 内容 |
| --- | --- |
| `account_bindings` | 主键升为 `(channel, claim, external_id)`，加 `claim` / `scope`（`claim` 缺省空串，旧代码仍可写） |
| `identity_unresolved` | 认不出的入站不丢：`(channel, claim, external_id, first_seen, last_seen, hits)`，同键 `hits` 累加 |
| `resolve_identity(conn, channel, claims)` | 按 claim 顺序**强 → 弱**命中即停；全未命中只记**最强** claim 一行（不把整串 claims 写进审计） |
| 老行回填 | 按 `external_id` 形状判 `claim`：`on_…` ⇒ `union_id`(tenant)、`ou_…` ⇒ `open_id`(app)、其余 ⇒ `username`(local)；**判不出的留空**，在线解析永不命中，需人工 bind |
| 改绑 | 默认拒绝（`already_bound` / 409）；`allow_move` 才改，旧归属进历史表。同一 `external_id` 在别的 claim 下指向别人 ⇒ `claim_conflict` / 409 |
| 迁移 | 牧笛仓 `scripts/migrate_bindings_claim.py`：`--check` 连接上 `PRAGMA query_only=ON`（一个字节不写）、`--apply` 用 `BEGIN IMMEDIATE` 包住重建，幂等 |

**验证**：牧笛仓 `tests/test_bindings_claim.py`（14 例：主键重建 / 形状回填 / 改绑拒绝与
跨 claim 冲突 / 强→弱命中顺序 / 未识别累加）；本仓 `scripts/verify_unified_identity.py`
在只读体检里核对牧笛侧主键是否已升级（未升级 ⇒ 结论 `未就绪`）。

### 8.4 观察期判据与实测

工具：`scripts/verify_unified_identity.py`（**默认只读**；唯一写操作是 `--apply` 建账本）。
操作手册：[`../runbooks/identity-uid-cutover.md`](../runbooks/identity-uid-cutover.md)。

体检给出的六条判据（全部成立才允许删旧键）：

1. 账本已建表且**有活绑定**（`identities>0` 且 `account_bindings` 活行 `>0`）
2. 牧笛绑定表已升到三元组主键
3. 观察窗口内**有 uid 写入**（> 0）—— 否则「旧键为 0」是空转的绿
4. 观察窗口内**旧格式新增行数 = 0**（`ou_` / `on_` / `un_` 与 `<framework>:<profile>`；`oc_` 群会话键不计入）
5. 观察窗口内**旧键行没有被更新**（活跃会话不再挂在旧键上）
6. Web 用户 `uid` 待回填 = 0

结论只有四种取值：`未就绪` / `尚需观察` / `可以移除旧键` / `数据不一致`（悬挂绑定）。
退出码 `0` 跑完 / `1` 数据不一致 / `2` 参数或路径错 / `3` `--strict` 且未达成收敛。

**实测（2026-11-21，本机只读，窗口 7 天）**

| 观测 | 数值 |
| --- | --- |
| 内核账本 | `identity.db` 不存在 ⇒ 未建表（入口代码已合入，网关进程仍是旧版） |
| 牧笛 | `accounts=10`；`account_bindings=0 行`，主键仍 `(channel, external_id)` ⇒ 未升级 |
| 旧键存量 | `sessions` 34 行（旧键 22 / 群键 12）、`memories` 442 行（旧键 326）、`skill_candidates` 442 行（旧键 261） |
| 近 7 天写入 | uid 新增 0；旧键新增 16（`sessions` 8 + `skill_candidates` 8） |
| Web | `web_users` 2 行，无 `uid` 列 |
| 结论 | `未就绪`（符合「代码已合入、尚未重启上线」的事实） |

这份数字就是**上线前的基线**：切流后第 3 条应立刻由 0 变正，第 4/5 条再逐日归零。

---

## 九、边界（明确不做）

- 不做登录体系与权限继承：身份只回答「是谁」
- 不拿渠道 ID 当主键：会话、记忆、回执、审计一律写 uid
- 不自动合并弱标识：`app` / `local` 之间的合并必须人工确认
- 不按显示名寻址：允许重名
- 不做 ID 回收：停用的 uid 永不复用
- 群会话不映射到个人：群成员是动态的，群需要独立的主体模型

---

## 十、验收

1. 同一人经两个不同应用接入 ⇒ 解析到同一个 uid（前提：两应用能提供同一 `tenant` 级 claim）
2. 同一人经两个无共同强 claim 的渠道接入 ⇒ 得到两个 uid，且不自动合并
3. 渠道标识只出现在绑定表；`sessions` / `memories` 的**新写入**不再出现 `open_id` 形态的键（历史行按 §八.3 暂缓，只读保留）
4. 未识别入站 ⇒ 消息不丢、`identity_unresolved` 记一行、`hits` 累加
5. 绑定冲突（同一 `(channel, claim, external_id)` 指向另一 uid）⇒ 默认拒绝，显式允许才改绑
6. 解绑后历史消息归属不变（软删，不删行）
7. 新增一个渠道只加绑定与适配器声明，内核无改动
8. 智能体注册仍幂等：同一 uid 重复注册不新建账号；uid 被他人占用 ⇒ 409
9. 只读体检 `scripts/verify_unified_identity.py` 在存量实例上跑通：输出账本计数、跨渠道同一人证据、旧键反查三类数字，且结论与实际状态一致（未上线 ⇒ `未就绪`；已收敛 ⇒ `可以移除旧键`）
