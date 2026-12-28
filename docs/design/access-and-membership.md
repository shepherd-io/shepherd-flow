# 接入补口：成员初始化、门户换票、身份只读、交付冻结

面向自部署团队的三处「有库函数、没入口」补齐，以及两处语义收紧。

## 一、项目成员与首个 owner（CLI）

新部署的授权自举问题：此前 `project create` 不写成员，而 `grant` 又要求授予者本身是成员 ——
没有入口时只能写 SQL。现在 `project create` 在同一事务里写入首个 owner，且 owner 必须
显式给一个**身份账本里的 active 账号**：

```bash
# 0) 建项目：owner 必填；cli:<OS user> 只作审计归属，不是可认证主体
shepherd project create <项目> --key KEY --path /abs/path --owner <内核 uid>

# 1) 首个 owner（只能对空成员项目执行一次；用于修复旧项目）
shepherd project owner init <项目> --uid <内核 uid> [--by <操作者标识>]

# 2) 授权 / 改角色（reporter / developer / maintainer）
shepherd project member add <项目> --uid <内核 uid> --role developer [--by <授予者>]
shepherd project member remove <项目> --uid <内核 uid> [--by <操作者>]
shepherd project member propose <项目> --uid <内核 uid> --role owner [--reason ...] [--by <提议者>]
shepherd project member approve <grant_id> --by <人类 uid>

# 3) 查成员
shepherd project member list <项目>

# 4) 处置历史不可认证 owner（cli:<OS user> / 非 active 账号）
shepherd project owner repair <项目> --from <旧 owner uid> --to <新 owner uid> --by <人类 uid>

# 5) break-glass owner 任命（**仅在项目没有任何活跃人类 owner 时**；#130）
shepherd project owner claim <项目> --to <active human uid> --reason <必填理由>
```

规则：

- `project create --owner` 的 uid 必须在身份账本里且为 active；校验失败项目回滚，不留孤儿
- `--created-by` 只记审计归属，默认 `cli:<OS user>`，不再自动升级为 owner
- `owner init` 只在「零有效成员」时成立（否则 `already_initialized`），绕过「授予者必须是成员」
- `member add` 走既有 `grant`：不可自我提权、不可授高于自己的角色、不可授给子 agent；
  **不直接接受 `owner`**（argparse 拒绝，须走 `member propose` + `member approve`）
- `owner` 可由 `maintainer` / `owner` 提议（`propose_grant`），但批准仍必须
  `_is_human` 且 `approved_by != proposed_by`；人类身份从 `accounts` → 身份账本
  `identities` 解析（生产 `flow.db` 没有 `accounts` 表）
- `member remove` 保留历史行；**最后一个 owner 不可撤**（`last_owner`），否则项目失去授权能力
- `--by` 缺省时取项目唯一的**可认证** owner（`cli:` owner 排除在外）；有多个 owner 或只有
  `cli:` owner 时必须显式给
- `owner repair` 只允许处置当前 active owner 中不可认证的账号（`cli:` 前缀 / 非 active /
  账本查无此人）：正常 owner 不得被覆盖；`--by` 必须是身份账本里的 active human，`--to`
  必须是 active 账号；同一事务撤销旧 owner 并授予新 owner

### 1.1 成员变更审计

成员写路径在同一事务追加 `domain_events`（`resource_type="project"`，
`resource_id=<project_id>`，`actor_uid` = 实际操作人），事件写失败按
`flow/events.append` 降级语义不破坏成员写入：

- `member.granted` —— 新成员；payload 含 `subject_uid`、`role`
- `member.role_changed` —— 已有成员改角色；payload 含 `subject_uid`、`from_role`、`to_role`
- `member.revoked` —— 撤销成员；payload 含 `subject_uid`、`role`
- `member.proposed` / `member.approved` —— 提议与批准；payload 含 `grant_id`、
  `subject_uid`、`role`（`approved` 同时带 `from_role` / `to_role`）
- `approve_grant` 落地时同时写成员变更事件（带 `grant_id`）与 `member.approved`；
  非 owner 路径复用 `grant`，不重复发两条成员变更事件
- `bootstrap_members` / `bootstrap_owner` 的初始成员也写 `member.granted`（`source=bootstrap`）

### 1.2 break-glass owner 任命（#130）

项目只剩智能体 owner（或没有任何活跃人类 owner）时，管理权可能彻底无法恢复。`#130`
提供**一个本地受证明的 CLI 动作** —— 它不是平台管理员的常设审批权，也不绕过 owner-tier
审批：

```bash
shepherd project owner claim <项目> --to <active human uid> --reason <必填理由>
```

判据：

- **操作者证明在进程内**：`profile_cli.operator.resolve_operator` 同时验证
  `profile.yaml` 的 `role: platform-admin` 与 `/proc/self/cgroup` 单元证明；不是已证明
  的 `admin` 一律拒（`platform_admin_required`）。**不新增 HTTP 端点**：HTTP 凭据证明
  不了调用进程的 unit。**没有 `--by`** —— 身份只取证明结果，argparse 直接拒未知参数。
- **操作者身份映射 fail closed**：证明出来的 profile 经 `subjects.resolve_identity`
  映射到 canonical uid（`agent.json` / 别名）；映射失败 / 歧义 / 账号状态不可得一律拒
  （`operator_identity_unresolved`）。
- **只在无活跃人类 owner 时可用**：复用
  `approval.project_actions.active_human_owner_uids`；只要项目里还有任一活跃人类 owner
  就拒（`409 active_human_owner_exists`）。任命完成后该人类 owner 立即生效，入口随即
  关闭 —— 不会变成常设旁路。
- **目标必须是 active human 账号**（`target_not_active_human`）：非成员可以（写入即成为
  owner），已在项目里的成员被提升为 owner。平台管理员是智能体时只能指定**另一个** active
  human（不能自设，`self_claim_forbidden`）；只有已证明的平台管理员本人映射到同一
  active human 账号时才允许 `--to` 自己。不撤销现有 agent owner。
- **单事务**：`BEGIN IMMEDIATE` → 校验 → 受守卫写入 `project_members`（复用
  `authz._guarded_upsert_membership`，成为/提升为 `owner`）→ 成员变更事件
  （`member.granted` / `member.role_changed`，`source=owner_breakglass_claim`）→
  **专用审计事件** `owner.breakglass_claimed`（`actor_uid` = 操作者 canonical uid，
  `actor_agent` = 操作者 profile；payload 含 `operator_profile` / `operator_uid` /
  `operator_role` / `operator_unit` / `operator_proven` / `operator_proof` /
  `target_uid` / `previous_role` / `reason` /
  `active_human_owner_uids`（无活跃人类 owner 的证据快照）/ `claimed_at_ms` /
  `self_claim`）→ `COMMIT`。审计事件写不进去 ⇒ 整笔回滚
  （`audit_event_unavailable`），不留无痕任命。`reason` 必填（`reason_required`）。
- **零 schema 变更**：复用 `project_members` 与 `domain_events`，不新增表/迁移
  （`066` 留给 #419）；`platform-admin` 不进 `ROLE_ORDER`；普通 `owner` 授予仍走
  `member propose` + 人类 `member approve`（`pending_human_approval` 不变）。
- 退出码：`0` 成功 / `1` 项目不存在或内部失败 / `2` 拒绝 / `3` 操作者身份证不出来。
  稳定错误码：`active_human_owner_exists`、`target_not_active_human`、
  `self_claim_forbidden`、`platform_admin_required`、`operator_identity_unresolved`、
  `reason_required`、`invalid_argument`、`project_not_found`、
  `audit_event_unavailable`、`project_members_unavailable`。

### 1.3 审批驱动的 owner 归属与旧数据修复（0.8.0 · #405）

- **审批建项目的 `created_by` / 首个 `owner`** 来自审批人解析结果 `decided_by_uid`（规范人类
  uid），不再是 `human:<open_id>` 现拼再解析：渠道键只作证据，经显式 `identity_links`
  归一；无链接保留聊天 uid；歧义 / 链接断 / 账本不可读 ⇒ `create_failed`（零项目、零成员、
  零路径）。规格见 [审批人规范身份](approval-identity.md)。
- **链接不是授权**：`member approve` / `grant` / `project owner repair` 的 uid 判定仍按字面；
  只有同人比较（自批、提议者 ≠ 批准者）跟随 active 链接（`same_human`）。所以「A 提议、
  B 批准」不会因为 A 已链接到 B 而被当成两个人。
- **旧数据**：`shepherd identity repair-approval-ownership`（默认 dry-run；`--apply` 强制备份 +
  单事务 + 幂等 + `ownership.decider_repaired` 事件）只修「active link 的 alias 且
  `created_by=alias` 且 alias 仍是 active owner」的审批误铸项目（`rename` / `merge`，
  保「至少一名 active owner」）；其余只列歧义清单，不动。
- 不改 `project_members` 的既有权模型，不新增表 / 迁移（身份链接表在 `identity.db`，
  `approval_requests.decided_by_uid` 走 flow 迁移 071）。

## 二、门户换票（POST /v1/auth/exchange）

浏览器不直连内核。门户服务端持共享密钥，为主体换一把**短票据**：

```bash
curl -X POST http://127.0.0.1:8767/v1/auth/exchange \
  -H 'Content-Type: application/json' \
  -H "X-Shepherd-Portal-Secret: $SHEPHERD_PORTAL_SECRET" \
  -d '{"uid":"<内核 uid>","ttl_seconds":600}'
# → {token, token_type, uid, audience, ttl_seconds, expires_at_ms}
```

- 主体必须**已存在**（只读身份账本），本接口**绝不铸号**
- 只允许 `kind=human`（智能体走 MCP，不走这里）
- TTL 夹在 `[60, 3600]`，默认 900
- 未配置 `SHEPHERD_PORTAL_SECRET` ⇒ 503（fail closed，不降级）
- 吊销仍走 `revoked_at_ms` / `authz_epoch`，下一次请求即失效；TTL 只限制泄漏窗口

登录态（门户 session）可以长期；业务票据短，两者解耦。

## 三、身份只读查询（GET /v1/identities/{uid}）

```bash
curl http://127.0.0.1:8767/v1/identities/<uid> -H "Authorization: Bearer ***"
# 已开通 → {exists:true, kind, status, handle, display_name, nickname, owner_uid, owner_display_name, owner_nickname, bindings:[...]}
# 从未开通 → {exists:false, status:"never_provisioned", owner_uid:"", owner_display_name:"", owner_nickname:"", nickname:""}
```

**纯读**：不创建身份、绑定、凭据或会话（账本缺失 / 无表按 `exists:false` 处理，
不建库）。门户可以放心用它判断「这个人开通了没有」，不再依赖会过期的结果缓存。

**owner 归属（#377 · D2）**：`kind == "agent"` 且当前 `agent_ownership` 为 active 时，
`owner_uid` 与 `owner_display_name`（owner 的 `identities.display_name`）对所有
**已登录调用者**可见（不按项目或调用者裁剪 —— owner 是责任关系，不是隐私关系）；
revoked / unbound / 人类 / app / 不存在 ⇒ 两个字段都是空串，且响应形状始终带这两个字段。
数据源是 active `agent_ownership`，不回退到 legacy `agent_keys.owner_uid` 自述。
归属申请明细与 `grants` 仍是 owner-only（见 [agent-ownership](agent-ownership.md) §六.1）。

**owner 展示名 `owner_nickname`（#397）**：同一投影恒带 `owner_nickname`（owner 的
`identities.nickname`），与 `owner_display_name` 同一行、**同一次查询**取回（不为每个
agent / owner 再读一次）。有 active owner 的 agent 才有值，其余（无 active owner /
revoked / unbound / 人类 / app / 不存在 / 老库缺 `nickname` 列）都是空串，键恒定存在。
`owner_display_name` 语义不变；客户端 owner 标签的展示顺序是
**`owner_nickname` → `owner_display_name`**（与 `nickname` → `display_name` 同一条规则）。

**展示名 `nickname`（#386）**：`GET /v1/identities/{uid}` 与批量解析每项恒带
`nickname`（`exists:false` 最小投影也给空串）。消费语义：**展示优先 `nickname`，为空
回落 `display_name`**；`display_name` 仍是 IdP / enrollment 真源，不要删除它的来源。
写入只走 `PATCH /v1/identities/{uid}`（`{"nickname": "<str>"}`；本人或 active agent 的
人工 owner；`""` 清除；trim / ≤80 字符 / 禁控制字符与换行 / 不得等于 uid；未知 404
`identity_not_found`；非 owner 403 `forbidden` `details.reason=identity_nickname_forbidden`；
请求体 / 昵称校验失败 400 `invalid_argument`）。详见
[agent-ownership](agent-ownership.md) §六.1 与 [unified-uid](unified-uid.md) §4.1。

**批量解析（POST /v1/identities/resolve）**：请求体 `{"uids": [...]}`（非空数组、
最多 200 项、每项非空字符串；非法输入 400）；重复 uid 去重并保留首次出现顺序；
响应 `{"identities": [...]}` 与去重后顺序逐项对齐，每项与上面的 detail 同形状
（不存在者给 `exists:false` 最小投影）。任意已登录调用者可用，只读、不走写侧审批 / 幂等。

### 3.1 外部身份解析（GET /v1/identities/lookup）

门户只知道外部身份提供方给的 `(issuer, tenant, sub)` 时（手上**还没有** uid），用这条接口换 uid：

```bash
curl "http://127.0.0.1:8767/v1/identities/lookup?issuer=workbench&tenant=acme&sub=u-42" \
  -H "Authorization: Bearer ***"
# 已开通 → {exists:true, uid, kind:"human", status:"active", handle, display_name}
# 从未开通 → {exists:false, status:"never_provisioned", uid:null}
```

规则（真源 `identity_lookup.py`）：

- **纯读**：不建号、不写绑定、不写 `identity_unresolved`、不碰会话。重复调用结果稳定，
  账本文件一个字节都不变（有回归用例钉住这一点）。
- **未开通是正常答案**（200 + `never_provisioned`），**不是** 4xx；账本读不动则是
  503 `identity_ledger_unavailable` —— 把「基础设施坏了」说成「这个人不该有账号」是最坏的降级方向。
- **明确拒绝**：未知 issuer ⇒ 403 `unknown_issuer`；租户不在该 issuer 的登记表里 ⇒ 403
  `tenant_not_allowed`；身份已停用 ⇒ 403 `identity_disabled`；映射指向非人类 ⇒ 403
  `identity_not_human`；同一外部标识被多个 uid 认领 ⇒ 409 `ambiguous_binding`；
  绑定指向不存在的 uid ⇒ 409 `identity_binding_dangling`。
- **不猜**：不按显示名 / 昵称 / 手机号模糊匹配，也不回落到「第一个匹配」；
  跨租户只按 `(issuer, tenant)` 键空间查，别人的租户里的映射看不见。
- **键空间与写入方同口径**：`channel = "<issuer>:<tenant>"`、`external_id = sub`、`claim` 不限定
  （所以嵌入窗写的 `workbench:<tenant>` 行天然可被解析）。粒度口径见
  [统一身份](unified-uid.md) §4.2；账本归属见 [身份联邦](identity-federation.md) §零。

**登记表**：issuer 是**登记名**（不是 URL），由服务端环境变量声明 —— 没登记 ⇒ 一个都不认（fail closed）：

```bash
# /etc/shepherd/api.env（API 进程；与 SHEPHERD_PORTAL_SECRET 同一份环境文件）
SHEPHERD_IDENTITY_ISSUERS='{"workbench": ["acme", "globex"]}'
```

`{"issuer": {"tenants": [...]}}` 的写法同样接受。空表不是「放行所有 issuer」，
而是「所有 issuer 都回 `unknown_issuer`」—— 宁可拒绝，也不靠默认值猜。

**鉴权**：与 §三 同级（有效凭据即可读，不额外授予任何权力）。本接口**不**校验
「谁可以查哪个租户」的角色 —— 租户隔离靠键空间与登记表，不靠调用方的角色表。

### 3.2 项目范围身份枚举（GET /v1/projects/{projectId}/identities）

上面几条都是「已知 uid / 已知外部键」的点读；**没有集合枚举**。补的是**项目范围**的
枚举（整库目录是另一条路由，见下面 §3.3），消费方是项目成员 / 智能体列表页：

```bash
curl "http://127.0.0.1:8767/v1/projects/prj-1/identities?kind=agent&status=active&limit=50" \
  -H "Authorization: Bearer ***"
# → {items: [{...与 GET /v1/identities/{uid} 同形状的投影（含可见 attributes）, project_role}],
#    next_cursor: "<opaque>" | null}
```

- **权限 `project:read`**（与 `/v1/projects/{projectId}/members` 同口径）：非成员 /
  项目不存在 ⇒ 404 `project_not_found`（两者响应逐字相同，不泄露存在性）。不新造
  `identity:read`、不新造 platform-admin。
- **只列当前有效成员**（`project_members.revoked_at_ms IS NULL`，撤销历史不出现）；
  每条 + `project_role`（当前有效成员角色）。条目还带 `last_seen_at_ms`（0.7.3 起；
  可见性见 §3.3 与 [account-identity](account-identity.md) §6.4 —— 共享项目的读者拿
  得到值）。
- **`kind` / `status` 过滤**：`kind` ∈ `human` / `agent`；`status` ∈ 身份账本合法枚举
  `active` / `disabled`（其余 400 `invalid_kind` / `invalid_status`）；空值 = 不过滤。
  未知参数 400 `unknown_parameter`，`offset` 400 `offset_not_supported`。
- **分页**：主游标 = `project_members` 既有 keyset `(granted_at_ms, id)`；签名 scope
  绑 `(projectId, viewer_uid, kind, status)`（跨项目 / 跨主体 / 换过滤 ⇒ 400
  `invalid_cursor`）。身份账本与 `flow.db` 分库，单次请求最多扫描 200 个成员行、整窗
  一次批量投影（查询次数不随条目数增长）；过滤命中率低时页可能不足 `limit`（可为空）
  并照旧带 `next_cursor` —— 按游标继续，不重复不漏行。
- `attributes` 是 §9.2 三档可见性的**同一套裁剪**（与点读逐项一致）：`public` 谁都能看，
  `project` 要求与目标共享 active 项目，`managers` 只有本人 / agent 的 active owner。
- 语义完整说明见 [account-identity](account-identity.md) §6.2；契约见
  [api-v1.yaml](../contracts/api-v1.yaml)；测试 `tests/test_api_project_identities.py`。

### 3.3 全局身份目录（GET /v1/identities，0.7.3 · #425）

项目范围枚举之外的另一半：**实例级**身份目录，供运维 / 控制面 app 一次性翻全库。

```bash
curl "http://127.0.0.1:8767/v1/identities?kind=agent&status=active&limit=50" \
  -H "Authorization: Bearer <持 identity:directory:read 的 app 凭据>"
# 未授权 → 403 {"code":"forbidden","details":{"reason":"identity_directory_scope_required"}}
# 已授权 → {items: [...IdentityProjection], next_cursor: "<opaque>" | null}
```

- **权限 = app 能力标签 `identity:directory:read`**（`app_profiles.scopes`，默认关闭）：
  凭据必须属于 `kind='app'` 的 active 身份，且该 app 的 scope 精确含此值（缺表 / 缺行
  / 坏数据 ⇒ 空集 ⇒ 403）。人类 / 智能体 / 无 scope 的 app ⇒ **同一** 403；不新造人类
  角色、不引入可伪造 header。授予 / 收回走
  `shepherd identity app-scope set <app-uid> --scopes identity:directory:read`（写
  `app_profiles.scopes` + 审计 `identity.app_scope_changed`；枚举调用本身不写事件）。
- **参数闭集** `kind` ∈ `human|agent|app`、`status` ∈ `active|disabled`、`limit`
  （默认 50 / 上限 200）、`cursor`；未知参数 400 `unknown_parameter`、`offset` 400
  `offset_not_supported`。**没有 `project_id` 过滤**（项目维度用 §3.2 的项目路由）。
- **排序 / 游标**：`(created_at, uid)` 升序 keyset；游标签名 scope 绑
  `(kind, status, viewer_uid)`，跨过滤 / 跨主体 / 跨路由复用 ⇒ 400 `invalid_cursor`。
  每页恒满，仅末页可短。
- **条目**：`IdentityProjection`（含可见 `attributes` 与 `last_seen_at_ms`），不带
  `project_role`，也不会出现 `exists:false`。`attributes` 复用 §9.2 三档裁剪（app 通常
  只读得到 `public` 档）。
- **与点读面的关系**：`GET /v1/identities/{uid}` / `resolve` / `lookup` 仍对任何已认
  证主体开放（要求已知 uid / 外部键）；枚举是唯一能发现未知 uid 的读面，只有它挂授权。
- **`last_seen_at_ms`**（同批）：`IdentityProjection` 的恒定键（`integer|null`），值 =
  该 uid 最近一次认证 / 被解析为身份的露面时刻（5 分钟节流粒度，不代表在线）。给值：
  本人 / active owner / 共享 active 项目成员 / 持 `identity:directory:read` 的 app /
  进程内 platform-admin；其余、停用目标、老库存量行均为 `null`（不区分「不可见」与
  「从未记录」）。不参与任何授权判定。
- 完整规格见 [account-identity](account-identity.md) §6.3（目录）与 §6.4（`last_seen_at`
  数据源 / 写入链 / 可见性）；契约见 [api-v1.yaml](../contracts/api-v1.yaml)。

## 四、交付冻结（提交即冻结）

- **交付一进待验收就冻结**：同一任务再交 ⇒ 409 `delivery_frozen`（`details.status = awaiting_acceptance`）
  - 理由：验收可能已经在看某一版；此时被顶替，就不知道验的是哪一版
- 冻结持续到结论落定：
  - `pass` ⇒ 任务 `done`，继续冻结
  - `reject` ⇒ 交付置 `rejected`，**解除冻结**，可提交下一版
- 同内容重复提交（待验收中）⇒ 返回**同一个 delivery_id**（`deduplicated`），不产生新版本
- 退回后原样再交 ⇒ 409 `no_change_since_rejection`（内容没改，没有新的验收意义）
- 存量兜底：升级前留下的「交付已 superseded、验收仍 open」的行，判结论仍 409 `delivery_superseded`

### 边界（git 钩子未接入前）

冻结只作用于**交付登记**，不作用于代码仓库：

- 开发者仍然可以 `commit` / `push`，平台看不到，也不拦 —— 真正的“代码写权冻结”要等 pre-receive 钩子
- 「验的是哪一版代码」目前由交付清单自证（artifacts 的 `sha256`）；平台**不校验** commit 是否存在、是否被 force-push 抹掉
- 因此现阶段验收应以 `delivery_id` 对应的清单为准，**不以分支 HEAD 为准**
- commit 锚定（强制 `git_commit` artifact + 判定前可解析校验）与推送拦截，属于钩子阶段的工作，届时一起联调验收

没有引入新的任务状态：验收仍挂在交付上，任务在判定前保持 `in_progress`，
判定通过才 `done`。这样阶段完成度、看板等既有口径不受影响。

## 五、MCP 校验改为牧笛正式接口

MCP 不再读牧笛的 `flute_agents` 表做明文比较（新账号的该列只是占位串
`agent_key:<hash>`，永远比不中）。现在统一调 `GET /api/v1/me`：

- 401 / 403 ⇒ 令牌无效、已撤销或账号停用
- 返回 `uid / handle / kind / status`，MCP 用 uid 解析内核映射
- 账号声明与令牌不符（uid/handle/display_name 都对不上）⇒ 拒绝

配置：`SHEPHERD_FLUTE_ENDPOINT`（默认 `http://127.0.0.1:8765`，经 `identity.flute_api_base()` 唯一解析；旧名 `SHEPHERD_FLUTE_URL` 仅兼容并已弃用）。

## 六、就绪自检错误分类

`--check` / `/ready` 的 `missing` 不再把「打不开」说成「缺表」：

- `missing_basis = io_error` ⇒ 附 `error`：库不存在 / 权限 / `-wal` `-shm` 条件不满足
- `missing_basis = schema` ⇒ 真的缺表/缺列
- 库不存在时 `missing = ["database"]`，不再列出 7 张表

## 七、Bug：与需求同类，走同一条流程

从「智能体要做什么」看，需求和 bug 没有区别：理解 → 改 → 交付 → 验收。区别只是**人类视角的分类**：

- 需求 = 新增 / 变更
- bug = 已有需求没做好的部分

所以不建第二套状态机，只给 Issue 加 `type` 分类：

列由 `ensure_schema` 的运行时补列落地（`_RUNTIME_COLUMN_DDL`，与迁移基线同构）；
实例的 `flow.db` 不跑 MigrationRunner，因此这里**不能只写迁移文件**。

- `type ∈ {story, bug}`，默认 `story`
- **claim / delivery / acceptance 一字不改**：bug 交付同样进 `delivery_manifests`，同样要独立验收
- 「步骤简单」表达为**少建 phase / task**，不是换流程、不是少一道验收
- 创建入口：
  - HTTP：`POST /v1/projects/{id}/issues`，body `{"title": "...", "type": "bug"}`
  - 智能体：`story(action="create", entity="story", type="bug")`（工具名暂未改名）
  - 命令层：`flow.commands.create_issue(..., type="bug")`
- 读面：`GET /v1/issues/{id|KEY}`、`GET /v1/projects/{ref}/issues/{number}`、`/v1/projects/{id}/issues?type=bug`；返回 `issue_id` / `issue_key`（如 `PAY-12`）/ `type`
- 旧路径 `/v1/stories` 与字段 `story_id` 保留一版，标记 deprecated

### `flow_bugs` 表怎么办

已退役：

- 代码里没有它的写入方；新库不再创建该表
- 旧库若仍保留该表，`open_bug` 门禁只读兼容，不新增写入
- 新 Bug 统一是 `issues.type='bug'`；是否把未关闭子 Bug 计入父需求门禁，等钩子联调时再定

### 尚未做

- bug 的严重级别、复现步骤等元数据（现在放在 `content` 里）
- bug story 与父需求的显式关联（`source_ref` 可先承载，但没有约束）

## 八、项目成员管理 HTTP API（#128）

门户通过 HTTP 管理项目成员，不需要数据库、CLI 或共享管理员凭据。
契约真源：`docs/contracts/api-v1.yaml`；实现：`api/app.py`（路由/鉴权/信封）+
`flow/commands.py`（事务命令）+ `flow/authz.py`（角色与授予约束）。

| 方法 | 路径 | 语义 |
|---|---|---|
| GET | `/v1/projects/{projectId}/members?limit=&cursor=` | 当前有效成员（keyset 分页） |
| GET | `/v1/projects/{projectId}/members/{subjectUid}` | 单成员投影 |
| PUT | `/v1/projects/{projectId}/members/{subjectUid}` | 添加成员或改角色 |
| DELETE | `/v1/projects/{projectId}/members/{subjectUid}` | 撤销成员资格 |
| GET | `/v1/projects/{projectId}/members/events?after=&limit=` | 成员变更事件读回（`member.*`） |

### 8.1 投影与版本

- 成员投影：`project_id / uid / role / status(active) / revision / granted_by /
  granted_at_ms / permitted_actions`。`permitted_actions` 从 `authz.ACTION_MIN_ROLE`
  推导（该角色允许的动作名，排序稳定）。
- **`revision` 复用活跃成员行的 `granted_at_ms`，不新增列/表/迁移**；
  `authz._guarded_upsert_membership` 保证它按 `(project_id, uid)` 单调递增
  （同毫秒连续变更也 +1），因此每次角色变更都会产生新的 revision。
- 条件版本：`If-Match: "rev=N"` 或 body `expected_revision` 至少给一个，二者都给必须
  一致。新成员 `expected_revision=0`；与当前版本不一致 ⇒ 409 `revision_conflict`
  （details 带 `current_revision` / `expected_revision`）。
- 写接口 `Idempotency-Key` 必填（缺失 ⇒ 400 `idempotency_key_required`）。同 key 同 body
  重试回放上次结果（含 201/200 状态码与版本），不重复变更、不重复写事件；同 key 不同
  body ⇒ 409 `idempotency_mismatch`。同角色重复设置是 200 no-op（不写事件）。
- 单成员 GET 返回 `ETag: "rev=<revision>"`；PUT 成功（201 新增 / 200 变更或 no-op）同样
  返回 `ETag`。

### 8.2 权限：一律 `project:member_manage`（owner 档）

- **owner 直通**：项目 owner 直接执行。
- **maintainer+ 非 owner → 202 审批**：沿用 #110b 的项目级审批请求（`approval_requests`，
  `action: "project:member_manage"`，payload 带 `operation: "put"|"delete"`、
  `subject_uid`、`role`、`reason`、`expected_revision`），响应为 pending 审批请求且
  **无任何业务副作用**；仅 active human 项目 owner 可批准（`self_approval` /
  `approval_decider_unavailable` / `forbidden_role` 语义与 #110b 相同）。
  批准时审批执行器调用同一个成员命令并传入 `approval_id / requested_by / approved_by`，
  业务写入与审批状态在同一事务内，**恰好执行一次**；若版本线在审批期间前进，命令返回
  `revision_conflict`，SAVEPOINT 回滚 → 409 `approval_execution_failed`，成员不变。
- **低于 maintainer ⇒ 403 `forbidden_role`；非成员 / 项目不存在 ⇒ 404**（不泄露项目
  存在性与成员关系）。
- **owner 角色授予不静默提权**：`authz.grant` 对 `owner` 固定拒绝；PUT `role=owner`
  的命令必须带人类审批上下文（经 #110b 审批产生），内部按既有 `propose_grant` +
  `approve_grant` 落地（人类审批、提议者不得自批、`approved_by != proposed_by`）。
  即使调用者是 owner，直接授予 owner 也返回 202 待人类审批请求。
- `authz.grant` 的四条约束原样生效：不可自我提权（403 `self_escalation`）、不可授给
  自己的子 agent（403 `grant_to_sub_agent`）、角色不超过自身、不可绕过 owner 二次确认。
- **委托自己拥有的智能体（#354）**：成员（reporter 及以上）给**自己拥有的智能体**
  PUT 成员行时，请求角色不超过调用者在项目里的角色 ⇒ 直接执行（201/200，不走审批）。
  他人智能体仍按既有方式拒绝或走审批；更高角色仍走原 403 / 202 路径。这是
  `grant_to_sub_agent` 唯一被放开的路径（仅项目成员写路径，经 `allow_own_agent`
  显式打开；CLI / 邀请等调用点逐字不变）。
- **项目角色天花板（#354）**：对任何 agent 主体，请求角色不得高于其人类 owner
  （`authz.owner_uid_of`）在本项目里的角色 —— 越界 ⇒ 403 `role_exceeds_owner`
  （`details` 含 `owner_uid` / `owner_role` / `requested_role` / `project_id`）。
  人类 owner 在本项目没有有效成员行 ⇒ 不施加天花板（与既有 owner ceiling 同一边界）。
  天花板与委托位相互独立：owner 也不能把别人的智能体（或人类 owner 角色更低的
  智能体）授到超出其人类 owner 的角色。

### 8.3 撤销与生效边界

- 撤销 = 标 `revoked_at_ms`（保留历史行）；不能撤销最后一个 owner（409 `last_owner`）。
  目标不是当前有效成员 ⇒ 404 `member_not_found`。
- 撤销后旧凭据的下一次受保护调用在主体核验的**项目级**因不再是成员而被拒（对外 404，
  审计记拒绝）；**其他项目成员资格不受影响**。不需要额外黑名单，成员表本身是唯一真源。
- 写路径无共享管理员凭据、无 DB/CLI 依赖：门户凭 `POST /v1/auth/exchange` 换出的短票据
  调本组接口即可完成全流程。

### 8.4 审计与事件读回（#72）

- 成员写路径在同一事务追加 `domain_events`（`resource_type="project"`，
  `resource_id=<project_id>`，`action` 为 `member.*`）：直接写含 `reason`；
  走审批时另带 `approval_id` / `requested_by` / `approved_by`（owner 角色授予还会经
  `member.proposed` + `member.approved` 记录 `grant_id` / `proposed_by` / `approved_by`）。
- 读取：`GET /v1/projects/{projectId}/members/events?after=&limit=`（返回 `EventPage`：
  `items` + `next_after`），只回本项目 `member.*` 事件，按事件 `id` 升序；非成员 ⇒ 404。
- 与 `idempotency` 的关系：同 key 重试不产生新事件；同角色 no-op 不写事件。

### 8.5 与归属绑定、授权作用域、API/MCP 有效权限的关系

- **归属绑定 ≠ 项目访问**：`agent_ownership` / `agent_keys` 只回答「这个智能体归谁」；
  项目访问由 `project_members` 决定。绑定本身不给项目角色，也不给管理权。
- **有效权限 = 凭据链各级全过**：归属级 →（智能体）授权作用域 ceilings →
  项目角色档位。成员写入只改 `project_members`（及事件），**不会**自动改写
  智能体的授权作用域（`agent_permission_grants`）；新加入的绑定 agent 是否可建
  issue 取决于它本来的 scope（`issue:write` 等）是否覆盖该动作。
- `project:member_manage` 在授权策略中显式为 `None`（永不授予智能体）：智能体凭据
  无论项目角色如何都不能直接执行成员写操作；人类 owner 凭据直接执行，或由
  maintainer+ 人类发起经人类 owner 批准（审批执行时用的是批准人的人类凭据）。
- **API 与 MCP**：两条入口共用同一套主体核验与项目角色判定；成员变更没有新增 MCP
  工具，MCP 客户端沿用既有的项目角色判定（被撤销成员后的下一次调用同样被拒）。
  集成方通过上述 HTTP 接口完成成员管理，再通过既有 API/MCP 调用工作项接口。

## 成员写路径 canonical UID（#149）

- 写边界（`authz.grant` / `propose_grant` / `approve_grant` / `bootstrap_members` /
  `revoke_member`、`put_project_member` / `delete_project_member`、`create_project`
  的 owner/agent、`project_tool._create_now` 的授权人与调用方）统一走
  `flow.subjects.resolve_member_identity`（`resolve_identity` + 写边界拒绝
  未绑定 `human:<external_id>`，不另起解析器）；profile ID / 绑定后的
  `human:<external_id>` / 别名 / uid 落库均为 canonical UID。
- 解析失败按 resolver 的 distinct code 返回（`identity_unknown` /
  `identity_ambiguous` / `identity_disabled` / `identity_resolution_failed`），
  API 400 一档，不伪装成 `member_not_found`，失败时不落库。
- 存量行兼容：管理 / 撤销 / 改角色可通过 canonical 目标命中 legacy active 行；
  `grant` / `put_project_member` 命中 legacy 行时原地 canonical 化（保留 member id /
  `granted_at_ms` / 角色）；已有 canonical active 行时按合并语义撤销 legacy 副本，
  不产生重复 active 行。`repair_owner` 的 `stale_owner_uid` 仍按原串定位不可认证行。
- `identity_migration.migrate_member_aliases` 读取 active `account_bindings`：
  `human:<external_id>` 按绑定解析（多个 → ambiguous、零个 → unresolved 跳过），
  其余仍按 `identity_legacy_aliases`；rename / merge（保留高角色）/ 事件 / dry-run /
  幂等语义不变。
