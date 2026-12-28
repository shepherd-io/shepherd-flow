# 审批人规范身份与旧数据修复（0.8.0 · #405）

> **一句话**：审批卡上的 `open_id` 只是**证据**，不是归属。它先经显式「身份链接」归到**规范人类 uid**（IdP / 登录侧那个带 `display_name` 的 uid），再谈 `owner` / `created_by`；没有链接就保留聊天 uid，证据不全就拒绝铸造归属。
>
> **面向读者**：改审批引擎 / 飞书网关 / 审批驱动写入（`project_create`、`cron renew`、`story archive`）/ 身份账本 / 项目成员与 owner 的贡献者。
>
> **前置阅读**：[审批与风险分级](approval.md) §4.5（审批人身份）、[统一身份](unified-uid.md)（binding 与 scope）、[智能体身份](account-identity.md)（uid / handle）、[接入补成员](access-and-membership.md) §1 / §8、[智能体归属](agent-ownership.md)（owner / `acting_as`）。

> 状态：**0.8.0 已落地（M1–M4）** —— 落地 `approval/decider_identity.py`（`resolve_decider`）、`identity_store`（`identity_links` + `active_link_of` / `canonical_human_uid`）、`approval/engine.py` + 迁移 `071_approval_decided_by_uid.sql`（`decided_by_uid` 双键）、审批驱动写入 + `same_human()` 接线、`approval/identity_repair.py`（`repair-approval-ownership`）、`cli.py`（`identity link|unlink|links|repair-approval-ownership`）；实施拆解见 §八。

---

## 零、结论（TL;DR）

1. 新增**显式身份链接** `identity_links`（`identity.db`，纯加表）：`alias_uid → canonical_uid`，只能由**进程内已证明的 platform-admin CLI** 建立 / 撤销。**不自动合并**两个 active 人类身份，不改绑 `account_bindings`，不删 / 不停用任何 uid。
2. 审批决策时解析**规范人类 uid** 并**双键落库**：`decided_by`（原始渠道键，不变）+ 新增 `decided_by_uid`（决策时的 canonical uid 快照；`''` = 未解析）+ `decided_by_name`（不变）+ `context.decided_identity`（证据）。判据：绑定命中 → 有 active 链接则跟到 canonical；无链接则**保留聊天 uid**；多候选 / 冲突 / 链接断 ⇒ **fail closed**（`decided_by_uid=''`，不写归属）。
3. 审批驱动的写入（`project_create` 的 `created_by` + owner 授权、`cron renew` 的 `approved_by`、`story archive` 回执的 `approved_by`）一律写 canonical uid；解析不到归属时 `project_create` 落 `create_failed`（不建项目、不授权、不留半截）。
4. 同人比较（自批、提议者 ≠ 批准者、`self_approval`）走 `same_human()`（跟随 active 链接）；**授权判定仍按写入的 uid 字面比较**，`acting_as=owner` 不跟随链接 —— 链接不是授权。
5. 旧数据只修**可证明**的：有 active `identity_links` 时，`projects.created_by = alias` **且**该 alias 仍是项目 active `owner` 的项目；命令默认 `--dry-run`，`--apply` 强制备份 + 幂等 + 追加审计；歧义项只报告不改。**不改** `approval_requests.decided_by`、`domain_events` 老行、老审批行的 `decided_by_uid`，不碰无关历史。
6. 零 HTTP 契约变更（操作数保持 196）；新增 flow 迁移 **071**（`approval_requests.decided_by_uid` 一列，四处同改纪律，见 §5.5）。

---

## 一、问题（#405 现状）

### 1.1 复现链路

1. 人在飞书审批卡上点「批准」→ `gateway/run_feishu.py`（`_resolve_approval_and_notify`）把回调里的 `open_id` 当 `decided_by` 传给 `approval_engine.resolve(...)`，落库 `approval_requests.decided_by = "ou_…"`。
2. `tools/project_tool.py::_create_now` 拼 `human:<open_id>` → `flow/subjects.py::resolve_member_identity()` → `account_bindings.external_id` → uid **A**（聊天侧，来自 `channel='feishu'`、`scope='app'` 的 `open_id` 绑定）。
3. `flow/projects.py::create_project(created_by=A)` → `projects.created_by = A`，`bootstrap_members` 把 `owner` 授给 A。
4. 同一个人的 IdP / 登录身份是**另一个** active human uid **B**（持 `display_name` / `nickname`，绑定 `workbench:<tenant>`；`scope='tenant'`），与 A 之间**没有共同键**。
5. 结果：审批建的项目 owner / `created_by` 落在无显示名的聊天侧 uid；审批读面显示空白名（账本分支读到空 `display_name`）；运维只能手工 `member propose → approve → remove` 把 owner 挪到 B。

### 1.2 根因（三条，缺一不可）

1. **审批记录只存渠道机器键** —— 决策那一刻没有把「规范 uid」落下来，下游只能各自重解析。
2. **解析层缺「规范人类身份」这一层** —— `human:<open_id>` 只到 `account_bindings` 的聊天侧 uid；账本里没有「A 与 B 是同一人」的**显式**事实。
3. **两处混用** —— 渠道键（app 级、路由职责）被当成归属键（`owner` / `created_by`），而归属需要唯一规范身份。

### 1.3 影响面

- `projects.created_by`（审批建的项目）、`project_members` 的 `owner` 行。
- `cron_grants.approved_by` 与 `cron_job_audit.changed_by`（`human:<open_id>`）、`issue_archive` 回执 `approved_by`。
- 审批读面展示名（`gateway/people_lookup.py::display_name` 的账本分支读到空 `display_name` ⇒ 空白 / 掩码）。

---

## 二、口径与不变量

- **I1 渠道键只作证据，不作身份**（`unified-uid.md` §二 / §三）。
- **I2 不猜、不自动合并**：不做 display_name / nickname / 邮箱 / 手机号 / 头像的模糊匹配；也**不**按「A 没有 display_name 而 B 有 tenant 绑定」这类启发式自动推（#405 建议选项 2，明确否决）。弱标识之间只能**由人确认后链接**。
- **I3 链接只影响归属解析，不改变授权判定**：鉴权仍按写入的 uid 字面比较（`project_members` / `authz.grant` / `agent_ownership` / `acting_as` 都不跟随链接）；**同人比较**（自批、提议者 ≠ 批准者）是唯一例外 —— 它比较的是「是不是同一人」，必须跟随链接，否则链接会成为自批绕过。
- **I4 审批记录双键**：`decided_by` 原样、不可变；`decided_by_uid` 是决策时快照，写了不改。
- **I5 证据不足 fail closed**：审批决策本身照常落库，但不得据此铸造归属（不写 owner、不写 `created_by`）。
- **I6 历史不改写**：老审批行的 `decided_by` / `decided_by_uid` 不回填；`domain_events` 只追加；修复只改可证明的 `projects.created_by` 与 `project_members` active 行。
- **I7 仅加不改**：新表 / 新列 / 新事件都是纯加法；没有 active 链接的部署行为与今天逐字一致。

---

## 三、证据模型：open_id / union_id / tenant / IdP 与 `account_bindings`

### 3.1 各标识能证明什么

| 标识 | 存储（`account_bindings`） | 稳定范围 | 能证明 | 不能证明 |
|---|---|---|---|---|
| 飞书 `open_id` | `channel='feishu'`, `claim='open_id'`, `scope='app'` | app | 「这个应用里的这个用户」（路由） | 跨应用同一人；登录身份 |
| 飞书 `union_id` | `channel='feishu'`, `claim='union_id'`, `scope='tenant'` | tenant | 同一租户内同一人（跨应用） | 与外部 IdP 是同一人 |
| 租户 | 只是键空间前缀（`channel='<issuer>:<tenant>'`） | — | 隔离范围 | 身份本身 |
| IdP 登录（workbench 等） | `channel='<issuer>:<tenant>'`, `claim='user_id'`, `external_id=<sub>`, `scope='tenant'` | tenant | 「这个 IdP 租户里的这个人」（**登录身份**） | 与聊天账号的对应 |

- 一个绑定三元组 `(channel, claim, external_id)` 由主键保证最多指向一个 uid；一个 uid 可有多条绑定（`unified-uid.md` §4.2）。
- `account_bindings` 只记录「渠道键属于哪个 uid」，**不记录两个 uid 是同一人**。

### 3.2 为什么还需要显式链接

```
飞书回调 (open_id)                IdP 登录断言 (issuer, tenant, sub)
      │ (feishu, open_id, scope=app)      │ (workbench:<tenant>, user_id, sub)
      ▼                                  ▼
   uid A（聊天侧）      ──???──      uid B（IdP 侧，display_name）
      ▲                                  ▲
  account_bindings                 account_bindings
```

A 与 B 之间**没有共同键**：`open_id` 是 app 级；`union_id` 只在飞书租户内稳定；IdP 的 `sub` 属于另一个 issuer。账本只能证明「open_id 属于 A」「sub 属于 B」，推不出「A 与 B 是同一人」。
⇒ 唯一合法证据 = **人确认的显式链接**（§四）。谁确认的、何时、为什么，全部落审计。

### 3.3 规范人类 uid（canonical human uid）的定义

- 定义：`kind='human'`、`status='active'`，且是某条 active `identity_links` 的 `canonical_uid`；或者自身没有任何 active 链接（自己就是规范身份）。
- 一个 uid 是 **alias** ⇔ 存在 active 链接 `alias_uid = uid`。alias 与 canonical **都**仍是 active human（**不合并行、不删、不停用**）。
- **canonical 资格**（链接操作的前置校验之一）：目标 `canonical_uid` 至少持有一条 active 的**登录侧绑定** —— `scope ∈ {tenant, global}` 且 `channel` 为 `<issuer>:<tenant>` 形态（即外部 IdP issuer 渠道；全局标识也算）。这是「IdP / 登录侧身份」的机器判据；纯 `open_id`（app）/ `local` 绑定不能单独把一个人升格为 canonical。
  - 若部署没有 IdP（只用了飞书登录），没有任何 uid 满足资格 ⇒ 没有链接 ⇒ 行为与今天一致（保留聊天 uid）。这是刻意的 fail-closed。

### 3.4 何时解析到 IdP uid / 何时保留聊天 uid（判定表）

| 情形 | outcome | `decided_by_uid` | 铸造归属？ |
|---|---|---|---|
| 凭据主体（HTTP / portal / CLI，active human） | `resolved`（via=`credential`） | uid（若该 uid 是 alias 则跟到 canonical） | ✅ 该 uid |
| 渠道键命中唯一 active 绑定 → active human，**有** active 链接 | `resolved`（via=`binding+link`） | **canonical uid** | ✅ canonical |
| 渠道键命中唯一 active 绑定 → active human，**无** active 链接 | `resolved`（via=`binding`） | **聊天 uid（保留）** | ✅ 聊天 uid（= 今天语义） |
| 同一决策多个 claim 命中**不同** uid / 候选不唯一 | `ambiguous` | `''` | ❌ fail closed |
| 无绑定 / 绑定指向不存在、停用或非人类 | `unresolved` / `invalid` | `''` | ❌ fail closed |
| 链接目标不存在 / 停用 / 非人类 / 成链（canonical 本身也是 alias） | `invalid` | `''` | ❌ fail closed |
| 机器键（`audit:*` / `system:*` / `agent:*` / 空） | `machine_key` | `''` | ❌ 不是人类（本来就不铸造归属） |
| 身份账本读不动（IO / 缺表） | `unavailable` | `''` | ❌ fail closed |

> 「保留聊天 uid」**只有**「没有 active 链接」这一条成立；**不**因为「A 没有 display_name」就去猜 B。

---

## 四、显式身份链接（Identity Link）—— 唯一的跨身份归并入口

### 4.1 数据模型（`identity.db`，纯加表、不占迁移号）

```
identity_links(
  link_id        TEXT PRIMARY KEY,            -- 'lnk_' + 16 位十六进制
  alias_uid      TEXT NOT NULL,               -- 被指向方（聊天侧 / 弱侧 uid）
  canonical_uid  TEXT NOT NULL,               -- 规范 uid（IdP / 登录侧）
  status         TEXT NOT NULL DEFAULT 'active',   -- active | revoked
  created_by     TEXT NOT NULL,               -- 操作者的规范 uid（由进程内证明 + 身份映射得出）
  operator_profile TEXT NOT NULL DEFAULT '',  -- 证明出来的 profile（审计）
  reason         TEXT NOT NULL,               -- 必填
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL,
  revoked_at     TEXT NOT NULL DEFAULT '',
  revoked_by     TEXT NOT NULL DEFAULT '',
  revoked_reason TEXT NOT NULL DEFAULT ''
)
CREATE UNIQUE INDEX idx_identity_link_active_alias ON identity_links(alias_uid) WHERE status = 'active';
CREATE INDEX idx_identity_link_canonical ON identity_links(canonical_uid, status);
```

- **一个 alias 只能有一条 active 链接**（部分唯一索引）；一个 canonical 可以接收多条 alias（一个人可能有两个聊天号）。
- 行只追加不复用：撤销是 `status='revoked'`（保留历史行），重新链接新建一行。
- 放进 `identity_store.py::_SCHEMA` 的语句元组，老库 `_ensure_schema()` 的 `CREATE TABLE IF NOT EXISTS` 自动建（与 `agent_ownership` 表同一纪律）；**只读路径**（`open_ledger_readonly`）不建表、不 ALTER（缺表 ⇒ 视为无链接）。
- 模块级只读接口（不建库）：
  - `active_link_of(alias_uid) -> Link | None`
  - `canonical_human_uid(uid) -> CanonicalLookup(uid, via, link_id, outcome)`：无链接 → `uid` 原样（`via='self'`）；有链接 → 复核 canonical 存在 / active / human / 不是 alias，否则 `outcome='invalid'`（**fail closed，不回退 alias**）。

### 4.2 前置校验（全部 fail closed；同一 `BEGIN IMMEDIATE` 事务内）

1. `alias_uid != canonical_uid`；
2. 两者都在账本、`kind='human'`、`status='active'`；
3. alias 至少有一条 active `account_bindings`（它是可达的渠道身份）；
4. canonical 至少有一条 active 的登录侧绑定（§3.3 资格）；
5. alias 没有 active 链接（同一对 ⇒ 幂等 no-op；不同对 ⇒ 拒绝 `alias_already_linked`）；
6. **无链**：canonical 本身不得是任何 active 链接的 `alias_uid`；alias 不得是任何 active 链接的 `canonical_uid`（否则拒绝 `link_chain_not_allowed`）；
7. `reason` 非空。

### 4.3 谁可操作

- **唯一入口：进程内已证明的 platform-admin CLI** —— 复用 `src/shepherd/profile_cli/operator.py` 的 `resolve_operator` / `_require_proven_admin`（`profile.yaml` 的 `role: platform-admin` + 进程 unit 证明），与 owner claim（#130）、身份属性 override（#442）同一判据。
- **不提供 HTTP 端点、不新增 app scope**：合并两个人类身份是信任根动作；HTTP 凭据证明不了调用进程的 unit；一个可授权的 app scope 等于把「合并身份」交给任意被攻破的 app。
- **不提供 `--by`**：操作者身份只来自证明结果（规范 uid 写 `created_by`，profile 写 `operator_profile`）。
- **双向证明的 self-service（本人自己点链接）** 不在 0.8.0：需要「已登录 canonical + 证明持有聊天键」同一会话的两次证明，属另一套交互面（见 §十一）。
- 无平台管理员证明 ⇒ 退出码 3 + `platform_admin_required` / `operator_identity_unresolved`（与 owner claim 同码）。

### 4.4 CLI 形态

```bash
# 预览（默认 dry-run，只读；列出双方绑定与受影响的归属计数）
shepherd identity link <alias_uid> --to <canonical_uid> --reason "…"
# → {alias_uid, canonical_uid, alias_bindings, canonical_login_bindings,
#    affected: {projects_created_by: n, owner_rows: n, approval_rows: n}, would_write: true}

# 落库
shepherd identity link <alias_uid> --to <canonical_uid> --reason "…" --apply

# 列出 / 撤销
shepherd identity links [--all]                              # 只读（默认只看 active）
shepherd identity unlink <alias_uid> --reason "…" [--apply]
```

- 无 `--apply` = dry-run；`--apply` 需要平台管理员证明；参数非法 / 前置校验失败退出码 2；内部失败 1；证明不出 3。
- `--json` 输出机读结果（默认人读摘要 + 机读字段）。
- **不改绑 `account_bindings`**：alias 的 `open_id` / `union_id` 绑定原封不动；飞书消息解析（`gateway/feishu_identity.py`）仍落到 A ⇒ 已有会话 / 记忆按 A 归属继续可用，不会「聊天上下文突然清空」。
- **不改行、不停用**：两条 `identities` 行都保持原样；A 变成被链接方（alias）。

### 4.5 幂等、撤销

- 重复 `link` 同一对（active）⇒ 幂等成功（不新行、不新事件、退出码 0）。
- `unlink` 幂等（已撤销 / 无链接 ⇒ 成功 no-op）。
- 撤销后：新决策回落「保留聊天 uid」；已写入的 `created_by` / owner / 审批快照**不回滚**（历史事实不变；要回收权属另走成员变更或再次修复）。
- 不允许热切换：把已链接的 alias 改指另一个 canonical，必须先 `unlink` 再 `link`。

### 4.6 审计

- 每个成功的 link / unlink 追加一条 `domain_events`（flow.db，与 `identity.app_scope_changed` 同一落点：`flow/commands.py` 的 `_emit(...)`）：
  - `identity.link_created` / `identity.link_revoked`
  - `resource_type='identity'`、`resource_id=alias_uid`、`project_id=''`、`actor_uid` = 操作者规范 uid
  - payload：`alias_uid` / `canonical_uid` / `link_id` / `reason` / `operator_profile` / `operator_proven` / `operator_proof`
- 事件写不进去 ⇒ 整笔回滚（`audit_event_unavailable`）：**不留无痕链接**。
- 不登记进自动化 trigger 目录（不是可订阅业务事件）。

---

## 五、审批人解析（决策时）与双键落库

### 5.1 新模块与调用点

新模块 `src/shepherd/approval/decider_identity.py`（平台无关、业务无关、只读）：

```python
@dataclass(frozen=True)
class DeciderIdentity:
    raw: str              # 原始 decided_by
    channel: str          # 'feishu' | ''（凭据主体）
    uid: str              # 可用于归属的 uid（canonical 或聊天 uid）；'' = 不可用
    chat_uid: str         # 未跟随链接的绑定 uid（'' = 未绑定）
    via: str              # 'credential' | 'binding' | 'binding+link' | ''
    outcome: str          # resolved | unresolved | ambiguous | invalid | machine_key | unavailable
    link_id: str = ''
    candidates: tuple[str, ...] = ()
    detail: str = ''
```

调用点：

1. **飞书卡片回调 / 后台决策**（`gateway/run_feishu.py::_resolve_approval_and_notify`）：在 `approval_engine.resolve(...)` 之前调用 `resolve_decider(decided_by, channel="feishu")`，把 `decided_by_uid` 与 `decided_identity`（证据 dict）一起传进 `resolve(...)`。**不在回调线程做网络查询**（不调 contact API 换 `union_id`；只用回调事件里已有的 claim）。
2. **HTTP 项目动作审批**（`approval/project_actions.py::decide_request`，由 `api/app.py::_decide_project_action_approval` 调用）：actor 来自已认证凭据 ⇒ `who.uid` 经 `canonical_human_uid()`（跟随链接）得到 `decided_by_uid`；`decided_by` 原样（仍为 actor uid）。
3. **其他 `approval_engine.resolve` 调用方**：一律显式传 `decided_by_uid`；不传 ⇒ 引擎写 `''`（**不猜**）。

### 5.2 解析算法

```
resolve_decider(raw, channel="feishu", claims=None) -> DeciderIdentity

① raw 为空                                       → machine_key（uid=''）
② raw 是 16 位 uid（凭据主体 / 已解析 uid）        → 账本查：active human? → resolved/credential（跟随链接）
                                                   否则 → invalid
③ raw 是机器键形态（audit: / system: / agent:）    → machine_key
④ raw 是 human:<external_id>                     → 取 external_id 当渠道键（兼容旧拼法）
⑤ 渠道键 → claims 列表：[(channel, claim, raw)] + 适配器已带的其它 claim
   逐条做**精确三元组**主键查：
     account_bindings WHERE channel=? AND claim=? AND external_id=? AND revoked_at IS NULL
   · 0 个 uid      → unresolved
   · 多个不同 uid  → ambiguous（候选列表；**不挑**「更强」的那个）
   · 1 个 uid      → 账本里不是 active human → invalid
                     canonical_human_uid(uid)：
                       有 active 链接且目标 active human 且不是 alias → resolved via='binding+link'，uid=canonical
                       有 active 链接但目标坏了                           → invalid（fail closed，不回退 alias）
                       无链接                                           → resolved via='binding'，uid=聊天 uid
⑥ 任何异常（账本读不动）→ unavailable
```

- 只做**精确三元组**查询，**不**用 `subjects._binding_uids_by_external` 那种跨 channel 按 `external_id` 扫的口径（那是歧义源）。
- 只读：绝不 `allow_create`；解析不铸号、不写 `identity_unresolved`。

### 5.3 失败语义

- 决策本身**照常落库**（approved / rejected + `decided_by` + `decided_by_name` + `decided_by_uid=''` + 证据 outcome）。
- 需要「审批人」当 actor 的**写路径**收到 `uid=''` 或非 `resolved` 时 **fail closed**：拒绝铸造归属（§6.1 的 `create_failed`；`cron renew` 的 `approved_by` 留空 / 拒绝落地），不产生半截数据。
- 所有 outcome 在 `approval_requests.context.decided_identity` 留证（§5.4）。

### 5.4 落库：双键 + 证据

| 列 | 语义 | 可变性 |
|---|---|---|
| `decided_by`（既有） | 原始渠道机器键（`open_id` / `audit:…`） | 决策时写，**永不改** |
| `decided_by_name`（既有） | 决策时刻的名字快照 | 决策时写，不回填 |
| `decided_by_uid`（**新增**） | 决策时解析到的**规范人类 uid**；`''` = 未解析 / 机器键 / 歧义 | 决策时写，**永不改**（同 name 快照） |

`context` JSON 追加 `decided_identity`（不改任何既有 key）：

```json
"decided_identity": {
  "raw": "ou_xxxx", "channel": "feishu", "outcome": "resolved",
  "via": "binding+link", "chat_uid": "<chat-side uid>",
  "canonical_uid": "<idp uid>", "link_id": "lnk_…",
  "claims": [["feishu", "open_id", "ou_xxxx"]]
}
```

- `approval_engine.resolve(…, decided_by_uid="", decided_identity=None)`：`decided_by_uid` 写列；`decided_identity` 合并进 `context`（JSON 保留原 key）。同一 UPDATE 把「先读后写」收紧为 `UPDATE … WHERE id = ? AND status = 'pending'` 并检查 rowcount —— 重复决策不会覆盖双键。
- 展示名解析链（`gateway/people_lookup.py::_ledger_name` / `display_name`）增加「跟随链接」：绑定到 A 后，先看 A 的 `display_name`，空则看 canonical B 的 `display_name`（**展示修复**，老卡也能读出名字）；`decided_by_name` 快照仍优先。

### 5.5 迁移（flow.db）与旧库兼容

- `decided_by_uid TEXT NOT NULL DEFAULT ''` —— 纯追加列、无 CHECK、无索引、无回填。
- 四处同改（与 043 `decided_by_name` 同一纪律）：
  1. `src/shepherd/approval/engine.py::SCHEMA_SQL`（新库建表带列）；
  2. `src/shepherd/approval/engine.py::_ensure_schema_on`（老库 `ALTER TABLE` 自愈，与 `decided_by_name` 同块）；
  3. `src/shepherd/flow/db.py::_RUNTIME_COLUMN_DDL`（flow.db 运行时自愈）；
  4. 新迁移 `src/shepherd/migrations/071_approval_decided_by_uid.sql`（`requires-table: approval_requests`；flow latest 070 → **071**；若实施时 071 已被占用则顺延下一空闲号并同步 `docs/design/migration-baseline.md` 与升级窗口测试）。
- 另改 `ApprovalRequest` dataclass、`_row_to_request`、`resolve()` 签名；`approval/project_actions.py::_view` **不**暴露新列（HTTP 契约不变，操作数仍 196）。
- **老库 / 老行**：`decided_by_uid=''` 不回填（I6）。读侧语义：空 = 当时没记（不要假装知道）；需要时按 `decided_by` 现解析（§6.5）。
- 不新增配置键 / 环境变量 / Python 依赖。

### 5.6 审计查询

```sql
-- 某个审批人的全部决策（新行直接查 decided_by_uid）
SELECT id, action, target, status, decided_by, decided_by_uid, decided_by_name, resolved_at
FROM approval_requests WHERE decided_by_uid = '<canonical uid>';
-- 机器键精确回查（永远可靠）
SELECT * FROM approval_requests WHERE decided_by = 'ou_xxxx';
-- 未解析的决策（需要人工看 / 可能属于歧义或机器键）
SELECT id, action, decided_by, status FROM approval_requests
WHERE status IN ('approved','rejected') AND decided_by_uid = '' AND decided_by <> '';
```

---

## 六、审批驱动的写入

### 6.1 `project_create`（核心）

`tools/project_tool.py::_create_now` 不再自拼 `human:<decided_by>` 再 `resolve_member_identity`：

```
uid, outcome = approval_identity.resolve_approval_actor(req)
  1) req.decided_by_uid 非空 → 用它（再经 canonical_human_uid 复核 active human）
  2) 否则（老行 / 直接构造的 req）→ resolve_decider(req.decided_by, channel=...) 现解析
  3) outcome != resolved 或 uid 空 → create_failed：
       code ∈ {approver_identity_unresolved, approver_identity_ambiguous,
               approver_identity_invalid, approver_identity_unavailable}
       —— 不建项目、不写 project_members、不写 project_paths（零半截）
```

- `created_by` = canonical uid；`owner` 授给同一个 canonical uid（`create_project` 既有逻辑：人 owner + 调用方 AI maintainer 不变）。
- 回执里 `approved_by` = canonical uid；`approval_id` 照旧。
- **兼容老行**：`decided_by_uid=''` 时现解析 —— 有链接则 canonical，无链接则聊天 uid（与今天一致）。

### 6.2 其他审批驱动动作（同一口径）

| 动作 / 位置 | 现状 | 0.8.0 |
|---|---|---|
| `tools/cron_tool.py` renew（`cron_grants.approved_by`、`record_job_audit(changed_by='human:<open_id>')`） | 写原始 `decided_by`（`open_id`） | 写 canonical uid（`approved_by`）；审计 `changed_by='human:<uid>'`；原始键留在 `approval_requests.decided_by` 可回查 |
| `tools/issue_archive.py` 归档回执 `approved_by` | `req.decided_by` 原样回显 | canonical uid（仅回执；`_archive_now` 不写归属列） |
| `approval/project_actions.py::decide_request`（HTTP owner-tier 审批） | `actor_uid = who.uid`（已是 uid） | 不变；同事务写 `decided_by_uid = canonical(actor)` |
| `flow/lifecycle_actions.py` / `flow/issue_gates.py` 的 `decided_by` | 已认证凭据的 actor uid | 不变（已是 uid 口径） |
| `pending_grants.decided_by`（成员 approve 的 `--by`） | 显式 uid | 不变；同人比较走 `same_human()`（§6.4） |
| `issue_phase_approvals.decided_by`（B 类审批，工具参数的自由文本） | 模型传入字符串，**不作为归属源** | 不改语义（不在本设计范围）；文档明示「审计自由文本，不铸造归属」 |

### 6.3 幂等与重复审批

- 审批行状态迁移只发生一次：`UPDATE … WHERE id = ? AND status = 'pending'` 并检查 rowcount；重复回调 / 重复调用返回既有视图，**不重写** `decided_by` / `decided_by_uid` / `decided_by_name`。
- `project_create` 的等待方在审批 guard 内只拿一次已决 `req` 执行 `_create_now`；重复触发由「同名项目已存在 ⇒ `project_exists`」兜底（不建第二个项目）。
- HTTP 项目动作审批：同决定重复请求 ⇒ 幂等 200（不重复执行）；冲突 ⇒ 409（既有语义不变）。
- 修复命令 / link 命令幂等（§4.5 / §7.3）。

### 6.4 权限链与同人比较

- **授权判定仍按 uid 字面**：`project_members` / `authz.grant` / `grants` 策略 / `agent_ownership` / `acting_as` / `project:read` 的 uid 比较**不**跟随链接。修复后权限落在 canonical uid 上，是因为**成员行本身被移到了 canonical**（显式、可审计），不是因为链接。
- **同人比较跟随链接** —— 新增 `flow/subjects.py::same_human(a, b)`（两边经 `canonical_human_uid` 归一后比较；读不到 / `invalid` ⇒ 按原字面比较，不因账本故障放宽）：
  - `flow/authz.py::approve_grant`：提议者 vs 批准者（现有 `_canonical_or_raw` 只到 uid；补跟随链接）—— 防「聊天侧 A 提议、portal 侧 B 批准」绕过自批禁令；
  - `approval/project_actions.py::decide_request` 与 `api/app.py::_decide_project_action_approval`：`actor == requester` 的自批判定；
- **`acting_as` 语义不变**：`X-Shepherd-Acting-As: owner` 仍取 `agent_ownership.owner_uid` 的字面值，不跟随链接；链接不得扩大 agent 的授权面。若该 owner 本身是 alias，需要本人另行修改归属（不在 0.8.0 自动改写；见 §十二）。
- **owner 归属语义**：
  - `projects.created_by` = 归属（谁授权建的）→ canonical uid；
  - `project_members.role='owner'` = 真正的授权 → canonical uid（审批建项目时同时授予）；
  - 修复之后：canonical 持 owner；alias 不再持该项目的 owner（被移到 canonical）；alias 仍保留自己的历史会话 / 记忆 / 审计行；
  - 不自动把 alias 的其他项目成员行（非审批驱动）改到 canonical —— 只在歧义清单里列出。

### 6.5 旧数据模型兼容

- 老审批行：`decided_by_uid=''`；消费方（`project_tool` 等）按现解析 fallback，结果与今天兼容（无链接 → 聊天 uid；有链接 → canonical）。
- 老 `projects.created_by` / `project_members.uid` 为聊天 uid：仍合法（都是 active human），授权语义不变；是否迁移由修复命令（§七）显式决定。
- 老 `decided_by_name=''`：既有实时解析兜底不变；额外获得「跟随链接取 canonical 名字」的展示改善。
- 读侧不做 join 假设：`identity_links` 缺表 / 缺列 ⇒ 视为无链接（fail-safe 到今天行为）。

---

## 七、旧数据清点与修复

> 本节设计命令与算法；**设计文档不直接改任何生产 DB**。

### 7.1 清点（inventory）

只读扫描（两个库分别只读打开；绝不建库 / 建表）：

| 类别 | 位置 | 口径 |
|---|---|---|
| 链接现状 | `identity.db::identity_links` | 全部行（active / revoked）；对应 `identities` 的 kind / status / display_name |
| 可疑身份对 | `identity.db::identities` + `account_bindings` | `kind='human' AND status='active' AND display_name=''`（无显示名） vs 同时满足 active + 非空 display_name + 登录侧绑定（`scope ∈ {tenant, global}` 且 `channel` 含 `:`）的候选；**只列不配**，各附绑定 |
| 审批记录 | `flow.db::approval_requests` | `action='project.create' AND status='approved'`；`decided_by` 为渠道键形状；`decided_by_uid` 为空（老行）；`context` 里的名字 / 项目键用于核对 |
| 项目归属 | `flow.db::projects` | `created_by` ∈ alias uid（或 active link 的 alias） |
| 成员行 | `flow.db::project_members` | `revoked_at_ms IS NULL AND uid ∈ alias`（按 role 分组，重点 owner）；`pending_grants` 里 `state='pending' AND subject_uid = alias` |
| 审计 / 事件 | `flow.db::domain_events` | `actor_uid = alias`（只统计、不改；append-only） |
| 其他审批派生 actor | `runtime.db::cron_grants.approved_by`、`cron_job_audit`（`human:<open_id>`）、`issue_phase_approvals.decided_by` | 只统计；**不在本修复改写** |
| 归属关系 | `identity.db::agent_ownership.owner_uid = alias` | 只统计（不在本修复改写） |

输出：`inventory.json` + 人读摘要（计数 + 每个候选项的证据 + 需要人确认的点）。

### 7.2 只修「可证明」的（决定规则）

对每条 **active** `identity_links`（alias A → canonical B）：

1. B 必须是 active human，且不是 alias（链校验，同 §4.2）。
2. 候选项目 = `projects.created_by = A` **且** 存在 active 成员行 `(project_id, A, role='owner')`。
   - 为什么：`project_create` 的审批路径固定写「`created_by` = 审批人 + `bootstrap_members` 给审批人 owner」——两处同时是 A 才是审批误铸的指纹。
   - 只有 `created_by = A` 而没有 A 的 owner 行 ⇒ **不修**（`not_approval_minted`，进歧义清单）。
3. 项目里有 `pending_grants` 指向 A ⇒ **跳过**（`pending_grant_on_alias`，进歧义清单）。
4. A 有 owner 行且 B 不是该项目 active 成员 ⇒ **rename**（原地改 uid）；B 已是 active 成员 ⇒ **merge**（见 §7.4）。
5. 其他 alias 成员行、A 的 revoked 行、其他项目一律不动。

### 7.3 修复命令设计

```bash
# 默认 dry-run（只读、零写入；可反复跑）
shepherd identity repair-approval-ownership [--alias <uid>] [--json]
# 落地：先备份，再单事务写入 + 追加事件 + 写报告
shepherd identity repair-approval-ownership --apply --reason "…" [--alias <uid>]
```

- `--apply` 需要**进程内已证明的 platform-admin**（同 §4.3；退出码 3 = 证明不出）。
- **强制备份**：`--apply` 前用 SQLite Backup API 把 `flow.db`（含 WAL 一致快照）与 `identity.db` 复制到 `$SHEPHERD_HOME/backups/repair-approval-identity-<UTC ts>/`（`flow.db` / `identity.db` / `report.json`）；备份失败 ⇒ 中止（不写一字节）。
- **单事务**：`BEGIN IMMEDIATE` 包住全部修改 + `domain_events` 追加；出错整体回滚。
- **幂等**：修完后 `created_by=B`、成员行 uid=B ⇒ 第二次跑 0 候选；link 已撤销 / 不存在 ⇒ 0 候选（不猜）。
- **审计**：每个被改项目追加 `ownership.decider_repaired`（`resource_type='project'`、`resource_id=project_id`、`project_id=project_id`、`actor_uid`=操作者规范 uid；payload：`alias_uid` / `canonical_uid` / `link_id` / `before` / `after` / `action`(`rename`|`merge`) / `approval_id`（若能按 `context` 对上）/ `reason`）。
- **不改**：`approval_requests`（含 `decided_by_uid`）、`domain_events` 老行、`project_members` revoked 行、`cron_grants`、`agent_ownership`、`project_paths`。
- **输出**：`applied` / `skipped`（带 reason 枚举）/ `ambiguous` / `counts` / `backup_dir`；`--json` 给机读。
- 退出码：0 成功（dry-run 或有变更 / 无变更）；1 失败（IO / 事务）；2 参数或前置校验拒绝；3 操作者无法证明。

### 7.4 修复算法（每个候选项目）

```
rename（B 不是该项目 active 成员）：
  UPDATE project_members SET uid = B WHERE project_id=? AND uid=A AND revoked_at_ms IS NULL
    -- 保留 role / granted_by / granted_at_ms；唯一索引 (project_id, uid active) 保证不撞
  UPDATE projects SET created_by = B WHERE id = ? AND created_by = A   -- 条件更新，CAS
merge（B 已是 active 成员）：
  若 B 的角色低于 A 的 owner：先把 B 提到 owner 并写 member.role_changed
  再撤销 A 的成员行（revoked_at_ms=now, revoked_by='repair:<operator>'）
  —— 保证任何时刻至少一名 active owner（B 是/将成为 owner）
  UPDATE projects SET created_by = B WHERE id = ? AND created_by = A
两条都追加 ownership.decider_repaired（同事务）
```

- 「至少一名 active owner」护栏：merge 时若 B 会被撤销且 B 不是 owner ⇒ 先提升再撤销；任一条件不满足 ⇒ 整个项目 skip（`owner_guard`），不改半截。
- 不动 `projects.created_at` / `id` / `project_key`；不动其他 owner 行。

### 7.5 歧义清单（只报告、不修）

- `canonical_not_active_human`（链接目标停用 / 非 human / 已成链）→ 该链接下全部候选跳过。
- `not_approval_minted`（`created_by=A` 但无 A 的 owner 行）。
- `pending_grant_on_alias`（存在 pending_grants 指向 A）。
- `multiple_owner_aliases`（项目同时有 >1 个 alias uid 的 owner 行 ⇒ 逐项目列出，等人裁定）。
- `link_revoked`（只有 revoked 链接 ⇒ 不修）。
- `approval_unmatched`（找不到对应的 `project.create` approved 审批行 —— 只警告，不阻止修复，因为 §7.2 的判据已足够）。

### 7.6 回滚与备份

- 回滚 = 停网关 / API 进程 → 用备份目录的 `flow.db` / `identity.db` 覆盖（WAL 文件一并处理）→ 重启。`report.json` 记录每个变更的 before / after，也可据此手工反向 `UPDATE`。
- 建议维护窗口执行（`BEGIN IMMEDIATE` 会阻塞写者）。
- 备份保留到下次发布后的观察期结束；不自动清理。

### 7.7 修复后核对

```sql
-- 1) 不应再有「active link 的 alias 持有 Owner 行且项目 created_by=alias」
SELECT p.id, p.name, p.created_by, m.uid, m.role FROM projects p
JOIN project_members m ON m.project_id=p.id AND m.revoked_at_ms IS NULL
WHERE p.created_by = '<alias uid>' OR m.uid = '<alias uid>';
-- 2) 每个被修项目有 canonical owner + 审计事件
SELECT * FROM domain_events WHERE action='ownership.decider_repaired' ORDER BY id DESC LIMIT 20;
-- 3) 二次 dry-run 必须 0 候选
```

### 7.8 测试 fixture

用 pytest fixture 构造两个临时库（不落生产数据）：

- `identity.db`：A（human，`display_name=''`，bindings：`feishu/open_id/ou_xxxx`（scope app）、`feishu/union_id/on_xxxx`（scope tenant））+ B（human，`display_name='示例名'`，binding：`workbench:acme/user_id/<sub>`（scope tenant））。
- `flow.db`：p1（`created_by=A`、active owner=A，对应一条 `project.create` approved 审批行）、p2（`created_by=A` 但 owner 是别人）、p3（A 是 owner 但 `created_by` 是别人）、p4（B 已是成员）、p5（有 `pending_grants` 指向 A）。

---

## 八、实施拆解（M1–M4）

| 里程碑 | 内容 | 落点 | 验收 |
|---|---|---|---|
| **M1 审批人解析 + 双键** | `decider_identity.py`；`identity_store` 只读 `active_link_of` / `canonical_human_uid`；`approval_requests.decided_by_uid`（迁移 071 + 四处同改 + dataclass）；`ApprovalEngine.resolve(decided_by_uid=, decided_identity=)` 条件更新；飞书回调接线；展示名跟随链接 | `src/shepherd/approval/decider_identity.py`、`src/shepherd/identity_store.py`、`src/shepherd/approval/engine.py`、`src/shepherd/gateway/run_feishu.py`、`src/shepherd/gateway/people_lookup.py`、`src/shepherd/flow/db.py`、`src/shepherd/migrations/071_approval_decided_by_uid.sql` | outcome 全表；双键只写一次；重放不覆盖；老库自愈；`decided_by_name` 为空时能显示 canonical 名字 |
| **M2 审批驱动写入 + 同人比较** | `project_tool` 用 `resolve_approval_actor`；`cron_tool` / `issue_archive` 的 `approved_by`；`same_human()` 接入 `authz.approve_grant`、`project_actions.decide_request`（含 `self_approval`）；HTTP 路径写 `decided_by_uid` | `src/shepherd/approval/decider_identity.py`、`src/shepherd/tools/project_tool.py`、`src/shepherd/tools/cron_tool.py`、`src/shepherd/tools/issue_archive.py`、`src/shepherd/approval/project_actions.py`、`src/shepherd/api/app.py`、`src/shepherd/flow/authz.py`、`src/shepherd/flow/subjects.py` | canonical owner / `created_by`；歧义 ⇒ `create_failed` 零写入；无链接 ⇒ 行为不变 |
| **M3 显式链接** | `identity_links` 表（`_SCHEMA`）；`link / unlink / links` 领域函数（校验 / 无链 / 幂等 / 事务）；CLI `shepherd identity link|unlink|links`（默认 dry-run、proven admin、`--apply`）；`identity.link_created` / `identity.link_revoked` 事件 | `src/shepherd/identity_store.py`、`src/shepherd/cli.py`（identity 子命令）、`src/shepherd/flow/commands.py`（事件 helper） | CLI 全路径；非管理员拒绝；无链；撤销；事件写失败整笔回滚 |
| **M4 清点 + 修复** | `repair-approval-ownership`（dry-run / apply / 备份 / 幂等 / rename|merge / skip / 事件 / 报告） | `src/shepherd/approval/identity_repair.py`、`src/shepherd/cli.py`、`tests/test_repair_approval_ownership.py` | dry-run 清单；apply 结果；二次 no-op；歧义不修；备份校验 |

> 所有 M 都**不改** HTTP 契约（操作数 196 不变）、不改 `resolve_identity` 语义、不改 `account_bindings`、不新增配置键 / 环境变量 / 依赖。
> 0.8.0 发布准备（版本号 / CHANGELOG / 升级说明）另卡，不在本设计内。

---

## 九、最小测试清单

| 测试文件 | 覆盖 |
|---|---|
| `tests/test_decider_identity.py` | 无链接 → 聊天 uid（`binding`）；有 active 链接 → canonical（`binding+link`）；凭据主体 → `credential`；多 claim 冲突 → `ambiguous`；无绑定 → `unresolved`；目标停用 / 非 human → `invalid`；链接断 / 成链 → `invalid`；机器键 → `machine_key`；账本缺表 / 读失败 → `unavailable`；解析不建号、不写库（只读断言） |
| `tests/test_identity_links.py` | 建表自愈（老库无表 → 自动建）；link dry-run 零写；apply 写行 + 事件；幂等；`alias_already_linked`；`link_chain_not_allowed`；非 human / 停用 / 无登录侧绑定的 canonical 拒绝；unlink 幂等；非 proven admin 拒（退出码 3）；事件写失败整笔回滚 |
| `tests/test_approval_decided_by_uid.py` | `resolve()` 写 `decided_by_uid` + `context.decided_identity`；`WHERE status='pending'` 条件更新；重放不覆盖；老库列自愈；`decided_by` / `decided_by_name` 不变；ProjectActionApproval 视图形状不变 |
| `tests/test_project_create_decided_uid.py` | approved req 带 `decided_by_uid=B` → `created_by=B` + owner=B；无链接 → 聊天 uid（旧行为）；`decided_by_uid=''` 老行 fallback；`ambiguous` / `invalid` → `create_failed` 且 projects / members 零新增；重复审批不重复建；cron renew / archive 的 `approved_by` 用 canonical |
| `tests/test_same_human.py` | alias / canonical 同人比较（自批拒绝）；无链接不变；账本不可读时按字面（不放宽）；`acting_as=owner` 不跟随链接（授权面不变） |
| `tests/test_repair_approval_ownership.py` | dry-run 只读（两库 hash 不变）；apply rename；merge（B 已是成员：提权 + 撤销 A）；`not_approval_minted` / `pending_grant_on_alias` / `canonical_not_active_human` skip；幂等二次 0 候选；备份存在；`ownership.decider_repaired` 事件；无关行零改动；无 active link → 0 候选（绝不猜） |

---

## 十、风险与缓解

- **链接指错人** → 归属 / owner 落到错的人：仅 proven platform-admin 可操作 + dry-run 展示双方绑定与受影响计数 + reason 必填 + 审计 + 可撤销；刻意不做批量 / 不做自动配对。
- **修复误动无关历史** → 只修「`created_by=alias` 且 owner=alias」的审批指纹项目；revoked 行 / 其他成员 / 事件 / 审批行一律不动；`--apply` 强制备份；单事务；事件留痕；二次 dry-run 验 0 候选。
- **fail closed 造成审批后建项目失败**（歧义 / 账本坏）→ 稳定错误码 + 可读消息 + 证据在 `context.decided_identity`；不留半截项目；运维按证据补链接后重试。
- **迁移 071 的升级窗口** → 四处同改 + `docs/design/migration-baseline.md` 更新 + `tests/test_migration_upgrade_window.py` 覆盖 043 / 049 → 071；老库 `ALTER` 幂等（duplicate column 兜底）。
- **跨库无分布式事务** → 解析只读（`identity.db`）在 flow.db UPDATE 之前完成；读失败记 `unavailable` 并 fail closed；不做跨库两阶段。
- **链接被当成授权** → 明确「授权按字面 uid」（I3）；仅同人比较跟随；`acting_as` 不跟随；测试钉住。
- **历史审批行无 `decided_by_uid`** → 读侧 fallback 现解析；不伪造快照；修复 / 审计以 `decided_by` 为准。
- **并发写** → link / repair 用 `BEGIN IMMEDIATE` + `busy_timeout`；建议维护窗口；备份用 SQLite Backup API 取一致快照。

---

## 十一、被否决的替代方案

1. **在 `resolve_identity` 里做启发式 canonical 解析**（A 无 `display_name` 且有 tenant 绑定的 B ⇒ 返回 B；#405 建议选项 2）—— 否决：跨弱标识猜测违反 `unified-uid.md` §3.3；多候选时选谁都是猜；无审计、无确认；会污染所有用 `resolve_identity` 的路径。
2. **自动合并两个 active 身份**（合并行 / 迁绑定 / 自动停用 alias）—— 否决：不可逆、无人工确认；历史归属与审计会被改写。
3. **把渠道绑定改绑到 canonical（`IdentityStore.bind(..., allow_move=True)` 把 `open_id` / `union_id` 从 A 移到 B；#405 建议选项 1）** —— 否决为**本设计**的主方案：它改的是**所有**飞书消息的身份解析（不止审批），现有会话 / 记忆 / 既有成员行按 A 归属的会「断档」；属于比「审批归属」大得多的运行时变更。需要的话另立设计（「身份统一」），本版不改绑定（见 §十二）。
4. **新增 HTTP 端点 / app scope 做 link** —— 否决：合并人类身份是信任根动作，HTTP 证明不了调用进程的 unit；可授权的 scope 会被滥用。
5. **只在读时现解析、不落 `decided_by_uid`** —— 否决：历史决策会随链接变化而漂移，审计不可复现；也无法按规范 uid 查询。
6. **回填老审批行的 `decided_by_uid`** —— 否决：回填 = 用今天的链接改写当时的证据（与 `decided_by_name` 不回填同一理由）；老行留空 + 读侧 fallback。
7. **只改 `project_tool`**（不修其他审批动作 / 不修数据）—— 否决：`cron renew` / `archive` 仍铸造原始键；已误铸的 owner 永远不会恢复。
8. **把链接施加在 `resolve_identity` 上（让 `human:<open_id>` 全局跟随链接）** —— 否决（本版）：会静默改变成员写入 / 授权的解析结果；本版只让「审批归属解析」与「同人比较」跟随，授权判定按字面。
9. **用 `display_name` / `nickname` / 邮箱 / 手机号匹配两个人** —— 否决：允许重名，且 `unified-uid.md` 明文禁止。

---

## 十二、范围外（明确不做）

- 不做登录体系 / 自助并号 UI（双向证明的 self-service 流程留待后续设计）。
- 不做「身份统一」的绑定改绑（#405 选项 1 的 `allow_move=True` 迁移）—— 另立设计；本版 link 只影响归属解析。
- 不改 `account_bindings`、不改 `resolve_identity` 对 uid 输入的语义。
- 不修 `agent_ownership.owner_uid`、`cron_grants.approved_by`、`issue_phase_approvals.decided_by` 的历史值（只在清点里统计）。
- 不自动改写非审批驱动的存在归属（alias 手工被加进的项目成员行、issue 指派等）。
- 不在设计阶段执行任何生产库修改；不新增 HTTP 契约操作。
