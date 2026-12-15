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
curl http://127.0.0.1:8767/v1/identities/<uid> -H "Authorization: Bearer <token>"
# 已开通 → {exists:true, kind, status, handle, display_name, bindings:[...]}
# 从未开通 → {exists:false, status:"never_provisioned"}
```

**纯读**：不创建身份、绑定、凭据或会话。门户可以放心用它判断「这个人开通了没有」，
不再依赖会过期的结果缓存。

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
