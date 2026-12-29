# workflow policy 克隆与存量 Issue 重绑（0.8.2 · #511）

> **一句话**：策略矩阵已经是数据（0.6.0 · #407），但它只往前走 —— 从 `default` 起步只能
> 手抄 14 条迁移边重建 payload，已存在的 Issue 也永远钉在创建那一刻的
> `workflow_policy_key` 上。本设计补两条**显式、可审计**的通道：**克隆**一份策略成新
> 策略（`POST /v1/workflow/policies/{policyKey}/clone`，`{policyKey}` 是源，含内置
> `default`），以及把**存量 Issue** 重绑到目标策略
> （`POST /v1/workflow/policies/{policyKey}/rebind-issues`，可按项目 + 筛选条件或按显式
> id 列表，先 dry-run 数数，结构性不可迁的**跳过并报告**、不静默写）。
>
> **面向读者**：改工作流配置命令层（`src/shepherd/flow/commands.py`）、策略/绑定解析
> （`src/shepherd/flow/workflow_config.py`、`status_policy.py`）、HTTP 路由与
> handler（`src/shepherd/api/app.py`）、契约
> （`docs/contracts/api-v1.yaml`）、`shepherd` 子命令（`src/shepherd/cli.py`）的贡献者。
>
> **前置阅读**：[工作项状态与角色](work-item-status-and-roles.md)（§3.2 状态迁移 ·
> §5 读取面 · §6 写接口 · §7 权限与错误码 · §10 待确认）、
> [事件自动化](event-automation.md)（工作流配置事件的上层消费者边界）、
> 0.6.0 的 `#407` 设计（迁移 062 的数据模型，见
> [迁移基线](migration-baseline.md) 与 `docs/releases/v0.6.0.md`）。
>
> 状态：**已落地（0.8.2 · M1 / M2）** —— 设计于 0.8.2 拍板并沉淀为本文；M1
> （`POST /v1/workflow/policies/{policyKey}/clone` + `shepherd workflow policy clone`）与
> M2（`POST /v1/workflow/policies/{policyKey}/rebind-issues` + `shepherd workflow policy
> rebind-issues`）均已合入，契约 196 → **199** 个操作（含 #541 的拒绝审计读面）。
> 测试清单见 §九，验收见 §十。

---

## 零、结论（TL;DR）

1. **克隆用独立端点，不往 `POST /v1/workflow/policies` 里加 `clone_from`**（§3.8）：路径
   `{policyKey}` 是**被拷的源**（正好表达「源不存在 ⇒ 404 `workflow_not_found`」），body
   只描述**新**策略（`policy_key` / `name` / `reason`）。这样不在最大的一支校验器上开
   「`clone_from` 与 `transitions` 同时给该听谁的」互斥分支 —— 那是典型的静默优先级陷阱。
2. **克隆语义是忠实拷贝**（§3.2）：拷贝源策略当前的 `initial_status` 与**全部迁移边**
   （`transition_key` / `from_status` / `to_status` / `effect` / `allowed_roles` /
   `allow_any_developer` / `require_reason`），新行 `builtin=0`、`revision=1`。**不**拷
   `revision`、**不**拷 `project_workflow_bindings`、**不**拷任何 Issue、**不**拷
   `workflow_role_presets`；源策略一字不改（连 revision 都不动）。拷贝前用**同一支**
   `_validate_policy_payload` 复核源 —— 坏源 ⇒ 400，不复制坏配置。
3. **命名与冲突**（§3.4）：`policy_key` 必填（由调用方给，**不**自动编号/不加后缀）、匹配
   `^[a-z][a-z0-9_]{1,39}$`、**不得**是内置保留 `default`（400 `invalid_workflow_config`
   / `reason=builtin_policy_immutable`）；目标 key 已存在 ⇒ 409 `version_conflict`
   （`reason=duplicate_key` + `current_revision`）。`name` 必填（两行同名是真实的可用性
   事故，克隆不偷偷沿用源名）。
4. **头的语义**（§5）：克隆新建的是**目标**策略 ⇒ `If-Match: rev=0`（与既有
   `create_workflow_policy` 同一条规则）；重绑写的是**既有**目标策略上的存量 Issue ⇒
   `If-Match` 是**目标策略**的 revision（过期 ⇒ 409 `version_conflict`）。两条命令都
   `Idempotency-Key` + `reason` 必填，都用 `_idem_guard`（失败释放占位），命令名不同
   （`clone_workflow_policy` / `rebind_issue_policies`）。
5. **重绑是目标策略上的动作端点**（§4.1）：`POST /v1/workflow/policies/{policyKey}/rebind-issues`，
   body 选择器**二选一**：`issue_ids`（显式列表，1..500、不重复、可跨项目）或
   `project_id` + `from_policy_key`（+ 可选 `status[]` / `issue_type` /
   `business_line_key` 过滤）。混用、缺项、空数组、超上限、重复 ⇒ 400 `invalid_argument`。
6. **可迁移判据只有一条**（§4.3）：`issue.status` ∈ 目标策略的**可达节点集**
   （从 `initial_status` 沿 `from → to` 走；与策略校验的 `validate_reachability`
   **同一支实现**）。策略校验已经保证「引用的状态都可达」，所以等价于「当前状态是目标
   策略的节点」。**不**查门禁、角色、assignee —— 那是运行期状态，不是策略属性。
7. **跳过 vs 失败**（§4.4）：结构性不可迁（`status_not_in_target_policy`）、已就位
   （`already_on_target_policy`）、已归档（`archived`）⇒ **跳过并报告**（200，`skipped[]`
   带原因，其余照写）；id 不存在 / 权限不足 / 目标策略缺失或坏 / 头或选择器非法 ⇒ **整批
   拒绝、零写入**。`dry_run=true` 走**同一段代码**只读不写：`planned` 就是真跑时的
   `applied`（同一把 `If-Match` 钉住目标策略版本时）。
8. **原子性**：整批一个 `BEGIN IMMEDIATE` 事务，逐行 `UPDATE … WHERE id = ? AND revision = ?`
   的 CAS，任一写失败 ⇒ 整笔回滚；跳过不算失败。被改的 Issue `revision + 1`（与
   `backfill_task_keys` 同语义），状态 / 角色 / assignee / 时间戳 / 归档列**一字不动**。
9. **权限逐项目**（§4.6）：`workflow:manage`（`maintainer` / `owner`，含智能体）。过滤模式
   按 `project_id` 判一次；显式 id 模式按选中 Issue 的**每个** project 判 —— 任一不足 ⇒
   403、零写入（**不**沿用「任意项目 maintainer 即可写全局配置」的口径：那会顺带改别的
   项目的 Issue）。克隆是全局策略写，沿用既有全局口径。
10. **审计**（§3.6 / §4.7）：克隆写一条 `workflow.policy_changed`（`operation="clone"`，
    payload 多 `cloned_from` + `cloned_from_revision`）—— 不新增 action 名；重绑**每个被改
    的 Issue** 写一条 `issue.workflow_policy_changed`（`resource_type=issue`，`before_rev` /
    `after_rev` 是 Issue revision），按 `request_id` / `idempotency_key` 分组即一批；不写批级
    事件，`applied == 0` 不写事件。
11. **读面**（§4.10）：`GET /v1/issues/{id}/workflow` 与 Issue 事件流自动反映新策略；新增
    **绑定漂移块** `existing_issues`（`PUT` 与 `GET /v1/projects/{id}/workflow-bindings`
    每行同形，派生不落库）回答「改了绑定以后还有多少存量 Issue 留在旧 key 上」。解析
    唯一真源抽出 `workflow_config.resolve_binding_row()`，`resolve_policy_key` 变薄封装。
12. **零迁移 / 零新配置 / 零新依赖**（§六）：不加表、不加列、不新增 schema 版本、不加配置
    键；旧库与旧 Issue 零改动（不自动回填、不自动迁移）。
13. **与 #510 是两条线**（§七）：本设计**不**触碰 gate decider 硬编码
    （`require_deciders` / `authorize_decider` / `role_assignee`），克隆不拷门禁**开关**
    配置，重绑不判门禁、不补 `reviewer_uid` / `qa_uid`、不改状态；判据是纯结构判据。
    `#510` 要动的是门禁判定层的可配置化 —— 0.8.3 已另行落地门禁判定人模式
    （`gate_deciders`，迁移 074；克隆随之**逐字拷贝**该策略字段，见 §七「0.8.3 更新」）。

---

## 一、问题（#511 现状）

### 1.1 两条断头路

`#511` 报的是同一条主线上的两个缺口 —— **项目想从内置 `default` 起步，走出自己的一套
策略，并且让存量 Issue 跟上**：

1. **没有克隆 / 复制。** `POST /v1/workflow/policies` 要求**完整的** `transitions` 数组
   （`WorkflowPolicyCreateInput.required = [policy_key, name, transitions, reason]`）。
   要从 `default` 起步，只能 `GET /v1/workflow` 把 14 条迁移边逐条读出来
   （`from_status` / `to_status` / `effect` / `allowed_roles` / `allow_any_developer` /
   `require_reason`，外加 16 条 `workflow_transition_roles` 的行），再手工拼回 payload。
   内置 `default` 只读是对的，缺的是「**以此为新策略的底稿**」这个动作。
2. **没有改存量 Issue `workflow_policy_key` 的通道。**
   `PUT /v1/projects/{projectId}/workflow-bindings` 只在 **Issue 创建时**被咨询
   （`resolve_policy_key`：`(issue_type, business_line_key)` 的
   `exact×exact > exact×* > *×exact > *×* > builtin` 优先级），结果**一次性**落进
   `issues.workflow_policy_key`。此后没有任何 API / CLI 能改这一列 —— 只有创建路径与
   迁移回填写过它。所以一个加了 / 改绑定的项目，**存量 Issue 永远留在 `default`**。

后果是实话实说的那句：一个项目带着 ~117 个 Issue 停在 `default`，它**无法**采用自定义
策略，除非直接改库 —— 那不是受支持、也没有审计的路径（`create_issue` 的注释里早写了
「之后分类变化**不**静默换策略（换策略要显式 rebind）」，但「显式 rebind」这个动作一直
不存在）。

### 1.2 现状基线（读代码可核对）

- **表**（迁移 062）：`workflow_policies(policy_key, name, initial_status, builtin, revision)`、
  `workflow_transitions(policy_key, transition_key, from_status, to_status, effect,
  allow_any_developer, require_reason)`、`workflow_transition_roles(policy_key,
  transition_key, role_key)`、`project_workflow_bindings(project_id, issue_type,
  business_line_key, policy_key, bound_by, bound_at_ms, revision)`、`issues.workflow_policy_key
  TEXT NOT NULL DEFAULT 'default'`。内置 `default` = 14 条迁移边 + 16 条角色行，`builtin=1`。
- **写命令**（`flow/commands.py`）：`create_workflow_policy`（`If-Match: rev=0`、目标 key
  已存在 ⇒ 409 `version_conflict` / `reason=duplicate_key`、`default` 保留 ⇒ 400
  `builtin_policy_immutable`）、`update_workflow_policy`（内置只读；同值 200
  `changed=false` 不涨 revision 不写事件）、`set_project_workflow_binding`（upsert；**不追溯**
  已有 Issue）。全部走 `_require_reason` + `_idem_begin` / `_idem_finish` +
  `_verify_workflow_manage` + `_workflow_event`（`before / after / revision / reason /
  actor / effective`）+ `_WORKFLOW_*_RESULT_FIELDS` 白名单。
- **读面**（`flow/workflow_config.py`）：`catalog()`（`GET /v1/workflow`）、
  `policy_view` / `list_policies`、`list_bindings` / `read_binding`、`binding_priority` /
  `resolve_policy_key`、`issue_workflow_view`（`GET /v1/issues/{issueId}/workflow`，含
  `workflow_policy_key`、`policy`、`available_transitions`、`available_actions`）。
- **策略加载**（`flow/status_policy.py`）：`load_policy` / `load_policy_for_row` 读并**校验**
  （坏配置 ⇒ `PolicyError`，读面 409 `workflow_config_invalid`，不回落宽松默认）；
  `Policy(initial_status, transitions=tuple[Transition, ...])`。
- **校验**（`workflow_config.validate_transitions` / `validate_initial_status` /
  `validate_reachability`）：`effect` 与目标状态绑定（进 `done` 只有 `confirm`、`normal`
  只能落到**自定义中间态**）、角色不得悬空、`reopen` 类 `require_reason` 必须为真、
  终态不得作为 `from_status`；**`validate_reachability` 从 `initial_status` 走一遍，
  要求「所有被引用的状态都可达」**。
- **CLI**：`workflow` 这一族**今天不存在**（`src/shepherd/cli.py` 有 `project` / `gate` /
  `automation` / `learning` / `soul` / `workspace` / `identity` / `ownership` … 没有
  `workflow`）。工作流配置目前只有 HTTP 面（外加 `project backfill-task-keys` 这类专用动词）。
- **路由接线**：`RouteSpec` 表（`api/app.py`）+ `_WRITE_HANDLERS` 映射 + 每个写命令一个
  `_WORKFLOW_*_RESULT_FIELDS` 白名单；`test_api_contract_conformance.py` 要求「契约操作 ==
  实现位 ∪ 未实现账本」（`PENDING_WRITE_OPS` 今天是空集），`test_api_identity_directory.py`
  还把契约操作总数写死成 `196`（新操作落地时**必须**同步，§8.3）。

### 1.3 根因

- **策略是模板，但只有「从零写」一条入口**：`create_workflow_policy` 的入参把「策略正文」
  和「策略身份」绑成一包，没有「以既有策略为底稿」的语义。
- **`workflow_policy_key` 是一次性快照**：创建路径写它、迁移回填它，但没有任何命令把它当作
  「可以改的列」—— 而「改它」恰恰是策略变更的**语义核心**（谁在旧策略下走到一半，要不要
  跟着换策略）。没有这个命令，那列事实上是不可变的，绑定就成了「只对新 Issue 生效」的开关。
- **读面缺少「漂移」这一格**：`PUT /workflow-bindings` 的注释说得很清楚「绑定变更不追溯已有
  Issue」，但响应里没有任何数字告诉你「还有多少存量 Issue 留在旧 key 上」—— 于是「要不要
  重绑」只能靠人去数库。

---

## 二、决策表（拍板 · 逐条可回溯到 §三 / §四）

| # | 决定 | 主要理由 | 否掉的做法 |
|---|---|---|---|
| D1 | 克隆是独立端点 `POST /v1/workflow/policies/{policyKey}/clone` | 源在路径 ⇒ 缺失可给真 404；不在最大校验器上开互斥分支；一操作一 schema | 在 `POST /policies` 加 `clone_from`（`clone_from` + `transitions` 谁优先 = 静默优先级） |
| D2 | 克隆 body = `{policy_key, name, reason}`，三者必填；`initial_status` 不接受 | 同值性与 `create` 对称；名字必须是人选的；`initial_status` 要用就 PATCH | 自动生成 key（`<src>_copy`）/ `name` 默认沿用源名（两行同名） |
| D3 | 克隆 = 忠实拷贝 + 用同一支校验复核源 | 不复制坏配置；源一字不改 | 克隆时顺手 `initial_status` 覆盖 / 连带拷绑定 / 连带拷 Issue |
| D4 | 克隆 `If-Match: rev=0`；不钉源版本；`cloned_from_revision` 如实记 | 写入的是目标新资源；任何合法源版本都是合法模板 | `If-Match` 解释成源版本（与 `create` 口径分叉） |
| D5 | 克隆命令名 `clone_workflow_policy`，`_idem_guard` | 同 key 不跨命令串味；失败释放占位 | 复用到 `create_workflow_policy` 的幂等命名空间 |
| D6 | 克隆审计复用 `workflow.policy_changed`（`operation="clone"` + `cloned_from` / `cloned_from_revision`） | 不新增 action 名（读面 / 订阅 / 目录零变化） | 新 action `workflow.policy_cloned` |
| D7 | 重绑端点 `POST /v1/workflow/policies/{policyKey}/rebind-issues` | 目标策略在路径，动作一目了然；与 `/archive` 一类动作端点同构 | `POST /v1/projects/{id}/workflow-rebinds`（显式 id 跨项目时语义别扭）/ 把 `rebind_existing` 塞进 `PUT workflow-bindings`（把绑定变更与批量数据变更耦合） |
| D8 | 选择器二选一：`issue_ids`（≤500）或 `project_id + from_policy_key`（+ 过滤） | 两种真实用法各有一条清晰表述；混用即拒 | 只给 `issue_ids`（117 个 id 手抄）/ 只给过滤（跨项目没法点名单） |
| D9 | 可迁判据 = 当前状态 ∈ 目标策略可达节点集（与 `validate_reachability` 同一支） | 单一真源，一个谓词；不引入运行期耦合 | 额外检查「至少一条可执行迁移」/ 查门禁与角色（动态且会误跳） |
| D10 | 跳过并报告 vs 整批拒绝（§4.4 判定表） | 结构性不可迁不该挡住其余 83 个；typo 的 id 不该被静默跳过 | 一条不合格整批 409 / 不合格静默略过 |
| D11 | 整批一个事务 + 行级 `revision` CAS；跳过不算失败 | 与 `backfill_task_keys` 同语义（整批单事务、逐条 revision+1） | 自动重试 / 部分提交 |
| D12 | 权限逐项目 `workflow:manage`；显式 id 跨项目时逐项目判 | 全局配置「任意项目 maintainer 即可写」不能用来改别的项目的 Issue | 沿用无 `project_id` 的全局口径 |
| D13 | 重绑 `If-Match` = 目标策略 revision | 「你这次可行性是基于哪一版策略算的」；行级并发靠 CAS | 逐 Issue revision（选择器模式拿不到）/ 不要 If-Match |
| D14 | 重绑 `dry_run` 走同一段代码、**不登记幂等** | dry-run 与真跑共用判据（`planned == applied`）；同 key 先预览再真做不会被重放吃掉 | dry-run 单独一条读端点（判据会漂成两份） |
| D15 | 重绑审计：每 Issue 一条 `issue.workflow_policy_changed`，不写批级事件 | Issue 事件流直接可读；`request_id` / `idempotency_key` 分组即批 | 一条批级事件（Issue 时间线里看不到）+ 一条摘要（两套账） |
| D16 | 绑定漂移块 `existing_issues`（PUT 与 GET 每行同形，派生不落库）；`resolve_binding_row` 做唯一真源 | 回答「改绑定后还有多少留在旧 key」；不加列不加迁移 | 落库计数列（要迁移、会锈）/ 只在文档里写「不追溯」 |
| D17 | 零迁移、零配置键、零新依赖；旧库旧 Issue 零改动 | 全部复用 062 已有的表与 `domain_events` / 幂等表 | 加 `cloned_from` 列 / 加 `rebind_batches` 表 |
| D18 | #510 明确不在本设计内（§七） | 两条线各自可验收；判据不混 | 顺手把门禁参数塞进策略 schema |

---

## 三、Clone（M1）

### 3.1 API 形状

```
POST /v1/workflow/policies/{policyKey}/clone
  If-Match: "rev=0"
  Idempotency-Key: <非空串>
  Content-Type: application/json

  { "policy_key": "custom_flow", "name": "自定义流", "reason": "从 default 起步" }
```

- `{policyKey}`（路径）= **源**策略 key，`default` **允许**（克隆内置默认策略是主要用例）。
- 成功 `201`，响应体：

```json
{
  "policy": { "policy_key": "custom_flow", "name": "自定义流", "initial_status": "open",
              "builtin": false, "revision": 1, "transitions": [ ...14 条，逐字拷贝... ] },
  "revision": 1,
  "changed": true,
  "cloned_from": "default",
  "cloned_from_revision": 1
}
```

- `WorkflowPolicyCloneInput`：`additionalProperties: false`；`required = [policy_key, name,
  reason]`；三个字段都是非空串（`reason` minLength 1，`policy_key` / `name` 走既有
  `validate_policy_key` / `validate_label`）。**不接受** `transitions` / `initial_status`
  （多给 ⇒ 400 `invalid_argument` / `reason=unknown_field`，与 0.7.x 新写口同一口径）。
- `WorkflowPolicyCloneResult`：`required = [policy, revision, changed, cloned_from,
  cloned_from_revision]`；`policy` 复用 `WorkflowPolicy`（含整张迁移表）。
- 路由接线：`RouteSpec("POST", "/v1/workflow/policies/{policyKey}/clone",
  "clone_workflow_policy", body_required=True)` + `_clone_workflow_policy` 处理器 +
  `_WRITE_HANDLERS["clone_workflow_policy"]` + `_WORKFLOW_POLICY_CLONE_RESULT_FIELDS`
  （白名单：`policy, revision, changed, cloned_from, cloned_from_revision`）。
- 与 `POST /v1/workflow/policies` 的关系：**只增不改** —— 老的创建口一个字不动。

### 3.2 语义：拷贝什么、不拷贝什么

**拷贝**（读源 → 用 `_validate_policy_payload` 复核 → 写新行 → 写迁移边与角色行）：

- `initial_status`；
- 每一条迁移边：`transition_key` / `from_status` / `to_status` / `effect` /
  `allow_any_developer` / `require_reason` / `allowed_roles`（角色矩阵逐条 OR 语义照抄），
  连 `transition_key` 都不改名（`transition_key` 的语义是「effect + from_status」，不是
  「策略内唯一编号」；改名会让两份策略的审计 payload 对不上账）。
- 源策略 `revision` 在**读的那一刻**的值 → 只进响应 `cloned_from_revision` 与审计 payload。

**不拷贝 / 不动**：

- 不拷源 `revision`（新策略 `revision = 1`、`builtin = 0`，与 `create_workflow_policy` 同形）；
- 不动 `project_workflow_bindings`（绑定是「选哪份策略」的**独立对象**，克隆既不新增也不改）；
- 不动任何 `issues.workflow_policy_key`（存量 Issue 的迁移走 §四 的重绑，不是克隆的副作用）；
- 不动 `workflow_role_presets`（预设按 `(business_line_key, role)` 分，不是按策略分）；
- 不动源策略行、源迁移边、源角色行（连源 `revision` 都不涨）；
- **不拷门禁开关**：源策略上没有门禁 on/off 字段（`review_required` / `qa_required` /
  `issue_gates` 都是项目 / Issue 级的，见 §七）。策略上的**门禁判定人模式**
  （`workflow_policies` 的 `review_decider_mode` / `qa_decider_mode`，0.8.3 · #510 M1 起）
  不是 on/off 开关，属于策略本体 ⇒ **逐字拷贝源**（源 `self_ok` 就拷 `self_ok`）。

### 3.3 校验与错误码（逐条）

| 条件 | HTTP | code | details |
|---|---|---|---|
| 缺 `Idempotency-Key` / `If-Match` / `If-Match` 不可解析 | 400 | `invalid_argument` | `idempotency_key_required` / `if_match_required` / `if_match_invalid`（既有 `_require_workflow_write_headers`） |
| `If-Match: rev=N`（N ≠ 0） | 409 | `version_conflict` | `current_revision: 0` |
| 缺 `reason` | 400 | `reason_required` | `reason: "reason_required"` |
| body 含未知字段（含 `transitions` / `initial_status`） | 400 | `invalid_argument` | `field: <第一个未知键>`，`reason: "unknown_field"` |
| `policy_key` 形态非法（非 `^[a-z][a-z0-9_]{1,39}$`） | 400 | `invalid_workflow_config` | `reason: "invalid_policy_key"` |
| `policy_key == "default"` | 400 | `invalid_workflow_config` | `reason: "builtin_policy_immutable"`、`policy_key` |
| `name` 空 / 超 `LABEL_MAX`（80） | 400 | `invalid_workflow_config` | `reason: "label_required"` / `"label_too_long"` |
| 目标 `policy_key` 已存在 | 409 | `version_conflict` | `reason: "duplicate_key"`、`policy_key`、`current_revision: <现存行 revision>` |
| 源策略不存在 | 404 | `workflow_not_found` | `policy_key: <源>` |
| 源策略读不出 / 校验不过（坏配置） | 400 | `invalid_workflow_config` | 源策略的 `reason`（如 `unknown_from_status` / `dangling_role` / `workflow_policy_unreachable`）+ `source_policy_key` |
| 调用者不是任何项目的 maintainer / owner | 403 | `forbidden_role` | 既有 `_verify_workflow_manage` 口径（不传 `project_id`） |
| 老库缺 `workflow_*` 表（062 未装） | 500 | `internal_error` | `missing_tables: [...]`（`_precondition`，与既有 workflow 写命令同口径，不静默绕过） |

> 源策略的校验**必须**复用 `_validate_policy_payload`（`name` 换成请求里的新 `name`，
> `initial_status` / `transitions` 用 `policy_view` 读出的源投影）：一份被手工改坏的策略
> （比如引用了已软删的状态或角色）不能通过「克隆」被洗成一份干净的新行 —— fail closed。

### 3.4 命名规则

- **`policy_key`**：调用方给（CLI `--key`），不在服务端生成。理由：自动编号
  （`<source>_copy` / `_2`）会造出「猜出来的名字」—— 调用方必须知道新 key 才能 PATCH 它，
  而 key 是稳定标识（绑定的值、事件 payload 的值）。服务端只做形态校验 + 保留 `default` 的
  拒绝 + 重复拒绝。
- **`name`**：调用方给，必填。不要「沿用源名」：`GET /v1/workflow` 里出现两行同名会让人
  分不清哪份是底稿（`name` 没有唯一约束，改不了这个事实；所以只能靠调用方给出可分辨的名字）。
- **`transition_key`**：照抄源（见 §3.2）。

### 3.5 幂等与重放

- 命令名 **`clone_workflow_policy`**（`_idem_path` 因此与 `create_workflow_policy` 分开：
  同一个 `Idempotency-Key` 不会在两条命令之间串味）。
- 用 `_idem_guard(work, credential, "clone_workflow_policy", body, idempotency_key)`：
  任何一条校验失败都 `fail(result)` 释放占位（客户端拿同一个 key 重试会重新得到同一判定，
  而不是 `idempotency_in_progress`），成功才 `_idem_finish` 回写 201 响应。
- `body` 哈希含 `policy_key` / `name` / `reason` / `source_policy_key`（路径参数也进哈希，
  否则「同一个 key 换个源」会拿到旧响应）。
- 重放语义沿用既有：同 key 同 body ⇒ 回放原响应（**不**产生第二轮写入与第二条事件）；
  同 key 不同 body ⇒ 既有幂等冲突（409）。

### 3.6 审计事件

复用 `workflow.policy_changed`：

- `resource_type = workflow_policy`，`resource_id = <新 policy_key>`；
- `before = null`，`after = <新策略完整投影>`（`policy_view` 的形状，含 14 条迁移边）；
- `revision = 1`，`before_rev = null`，`after_rev = 1`（`_workflow_event` 已有口径）；
- payload 增两个字段：`cloned_from`（源 key）、`cloned_from_revision`（读源那一刻的 revision）；
  既有 `operation` 写 **`"clone"`**；`reason` / `actor` / `effective_uid`（被代理时）/
  `request_id` / `idempotency_key` 照旧。
- **不**给源策略写事件（源没变）；**不**新增 action 名 —— 事件订阅 / 读面过滤按
  `workflow.policy_changed` 的既有消费者不受影响，靠 `operation` 区分 create / update / clone。

### 3.7 CLI 形状（`shepherd workflow …` 新子命令族）

`src/shepherd/cli.py` 今天没有 `workflow` 一族。本设计只加**这两个新动作**的 CLI，不顺手
造 `workflow status / role / policy list` 系列（那是另一个卡片的范围，§十二）。

```
shepherd workflow policy clone <source_key> --key <new_key> --name <name> --reason <text>
                               [--as <uid>] [--db <path>] [--json]
```

- `<source_key>` 位置参数 = 源（`default` 合法）；`--key` / `--name` / `--reason` 必填。
- `--as <uid>`：全局策略写没有 `project_id` 可用来猜操作者 ⇒ **必填**（与
  `automation` 的操作者口径一致：调用 `flow_subjects.Credential(uid=actor)`；缺 ⇒ 打印
  「需要 --as <uid>」并退出 2）；`--db` 默认按部署解析（与其它 flow 子命令同）；`--json`
  打印完整结果。
- `expected_revision=0`（等价 `If-Match: rev=0`），`idempotency_key=f"cli:{uuid4().hex}"`
  （CLI 一次调用一把新 key，与 `automation create` 同一写法）。
- 成功文本一行：`cloned policy custom_flow from default (source rev=1) → rev=1`；
  失败走既有 `_fail(result)`（打印 code + message，退出 1）；参数非法退出 2。

### 3.8 为什么不是 `clone_from`（否掉的方案）

| 维度 | 独立端点（采用） | `POST /policies` + `clone_from` |
|---|---|---|
| 源不存在 | 路径参数缺失 ⇒ 真 404 `workflow_not_found`（与 `PATCH /policies/{policyKey}` 同码） | 只能塞进 400 的 `details.reason=clone_source_not_found`（POST 上 404 语义别扭） |
| 与 `transitions` 互斥 | schema 里根本没有这两个字段 | 必须在最大的那支校验器里判「给了 clone_from 又给 transitions 听谁的」—— 判错就是静默覆盖 |
| 契约 | 一操作一 schema（`WorkflowPolicyCloneInput`） | 老 schema 长出新分支，`required` 列表作废（`transitions` 不再是恒必填） |
| 幂等 | 命令名独立 `clone_workflow_policy` | 与 `create_workflow_policy` 共命令名（同 key 跨形态） |
| 路由成本 | 一条 `RouteSpec` + 一个处理器（本仓已有 20+ 条动作式子路径，如 `…/archive`、`…/selection`） | 零新路由，但改一支现成的大函数 |

`#511` 的 Expected 里两种形状都给了；这里选独立端点。

---

## 四、存量 Issue 重绑（M2）

### 4.1 API 形状

```
POST /v1/workflow/policies/{policyKey}/rebind-issues
  If-Match: "rev=<目标策略当前 revision>"
  Idempotency-Key: <非空串>
  Content-Type: application/json

  # 模式 A —— 过滤：本项目里「当前在 default 上」的 Issue
  { "project_id": "prj-...", "from_policy_key": "default",
    "status": ["open", "in_progress"], "issue_type": "story",
    "reason": "项目切换到自定义策略", "dry_run": true }

  # 模式 B —— 显式名单（可跨项目）
  { "issue_ids": ["iss-1", "iss-2"], "reason": "指定这几个", "dry_run": false }
```

- `{policyKey}`（路径）= **目标**策略 key（必须存在且能过 `load_policy`）。
- 响应 `200`（dry-run 与真跑同 200；真跑不是 201 —— 没有新建资源）：

```json
{
  "policy_key": "custom_flow",
  "policy_revision": 3,
  "dry_run": false,
  "matched": 117,
  "planned": 83,
  "applied": 83,
  "changed": true,
  "skipped_counts": {"status_not_in_target_policy": 34},
  "skipped": [
    { "issue_id": "iss-9", "project_id": "prj-a", "status": "resolved",
      "current_policy_key": "default", "reason": "status_not_in_target_policy" }
  ],
  "items": [
    { "issue_id": "iss-1", "project_id": "prj-a", "status": "open",
      "from_policy_key": "default", "to_policy_key": "custom_flow", "revision": 4 }
  ]
}
```

字段语义（写进契约的 description，实现与测试对同一份）：

- `matched` = 选择器命中的 Issue 数；`planned` = 其中**可迁**的（写条件满足）；`applied` =
  实际写入数（dry-run 恒 0，真跑 = `planned`）；`matched = planned + len(skipped)`；
- `changed` = `applied > 0`（dry-run 恒 `false`）；
- `items[].revision` = 写入后的 Issue revision（dry-run 时是**当前**值，因为没写）；
- `skipped[].reason` ∈ `archived` / `already_on_target_policy` /
  `status_not_in_target_policy`（§4.4 判定表）；
- `skipped_counts` 是按 reason 的计数（空集省略键？**不**：给空对象 `{}`，形状稳定）。

`WorkflowIssuePolicyRebindInput`：`additionalProperties: false`；`required = [reason]`；
字段 `issue_ids` / `project_id` / `from_policy_key` / `status` / `issue_type` /
`business_line_key` / `reason` / `dry_run`。`WorkflowIssuePolicyRebindResult`：`required =
[policy_key, policy_revision, dry_run, matched, planned, applied, changed, skipped_counts,
skipped, items]`。

路由接线同 §3.1 的清单：`RouteSpec("POST", "/v1/workflow/policies/{policyKey}/rebind-issues",
"rebind_issue_policies", body_required=True)` + `_rebind_issue_policies` +
`_WRITE_HANDLERS["rebind_issue_policies"]` +
`_WORKFLOW_ISSUE_REBIND_RESULT_FIELDS`。

### 4.2 选择器（互斥 · fail closed）

**模式 A · 过滤**（`project_id` + `from_policy_key` 同现才成立）：

| 字段 | 必填 | 规则 |
|---|---|---|
| `project_id` | 是 | 项目存在（否则 404 `project_not_found`，与既有项目读口径一致）；非成员 / 不可见 ⇒ 404（不泄露存在性） |
| `from_policy_key` | 是 | 现存策略 key 或 `default`（老库无策略表时 `default` 仍成立）；不存在 ⇒ 404 `workflow_not_found`（typo 不静默变成「命中 0 条」） |
| `status` | 否 | 状态目录里**存在且未软删**的 key 数组（去重保序；空数组 ⇒ 400，怕「以为筛了实际没筛」）；未知 key ⇒ 400 `invalid_argument` / `reason=invalid_status_filter`（`allowed` 列目录） |
| `issue_type` | 否 | `story` / `bug`；`*` ⇒ 400（通配在筛选里等于「没筛」，拒绝歧义） |
| `business_line_key` | 否 | 已定义业务线（走 `validate_business_line_ref(..., allow_wildcard=False)`）；`*` ⇒ 400 |

**模式 B · 显式名单**：`issue_ids` 非空数组，1..`MAX_REBIND_ISSUE_IDS`（**500**），
不得有重复（重复 ⇒ 400 `invalid_argument` / `reason=duplicate_issue_id`），不要求同项目。
**上限的理由**：这是请求体大小护栏（500 个 id ≈ 20 KB），不是业务限制；过滤模式**不设**上限
（它的边界是「一个项目的全部 Issue」，靠事务与 dry-run 兜）。

**混用 / 缺项一律 400 `invalid_argument`**（`details.reason` 点名）：
`selector_mode_conflict`（`issue_ids` 与 `project_id` 同时出现）、`selector_required`（两者都
没给）、`from_policy_key_required`（只给了 `project_id`）、`filter_without_project`（给了
`status` / `issue_type` / `business_line_key` 却没进过滤模式）、`issue_ids_empty` /
`issue_ids_too_many` / `duplicate_issue_id`、`invalid_issue_id`（非字符串/空串）。

### 4.3 可迁移判据（唯一）

```
eligible(issue, target_policy)  ⇔  issue.status ∈ reachable_statuses(target_policy)
```

- `reachable_statuses(policy)`：从 `policy.initial_status` 出发，沿
  `transition.from_status → transition.to_status` 做 BFS 得到的节点集（含起点）。
- **与 `validate_reachability` 共用一支实现**：把 `workflow_config.validate_reachability`
  里的 BFS 提成 `reachable_statuses(initial_status, transitions) -> set[str]`，校验器改成
  「`referenced - reachable` 必须为空」，重绑调用同一支（`workflow_config.policy_status_nodes(
  policy) -> set[str]` 薄封装）。**禁止**两份实现 —— 判据与校验分家就会漂。
- 为什么等价于「当前状态是目标策略的节点」：目标策略已经过 `load_policy` 的校验
  （引用到的状态都必须从 `initial_status` 可达）⇒ 节点集 = 被引用的状态集 ∪
  `{initial_status}`。重绑只需 `load_policy(target)` 成功后取节点集，不必重跑结构校验。
- **不**检查的东西（写进契约 description，避免读者以为漏了）：
  - 不查门禁 / `reviewer_uid` / `qa_uid`（`#510` 的边界，§七）；
  - 不查该 Issue 的角色是否能执行某条迁移（`issue_roles` 与 `available_transitions[].executable`
    是运行期状态；目标策略可能要求 reviewer，而 issue 的 reviewer 槽位可以事后补）；
  - 不查 `role_selection` 的项目可用角色（同样动态；重绑只改策略选择，不改角色选择）；
  - 不补角色预设（`create_issue` 才会按预设自动填 `issue_roles`；重绑**不**做，§十二）。

> 例子：目标策略从 `open` 出发只有 `open → in_progress → resolved → done` 与
> `in_progress → reopen → in_progress`，节点集 = `{open, in_progress, resolved, done, reopen}`。
> 一个停在 `reviewed` 或 `accepted` 的 Issue（比如用了自定义 `review_pass` 但目标策略没有这条
> 边）⇒ **跳过**（`status_not_in_target_policy`），其余 83 个照迁。

### 4.4 跳过 vs 失败（判定表）

**整批拒绝**（4xx，**零写入**、不写事件、不落幂等记录）：

| 情形 | HTTP | code | details.reason |
|---|---|---|---|
| 缺 `Idempotency-Key` / `If-Match` / 不可解析 | 400 | `invalid_argument` | `idempotency_key_required` / `if_match_required` / `if_match_invalid` |
| 缺 `reason` | 400 | `reason_required` | `reason_required` |
| 未知 body 字段 | 400 | `invalid_argument` | `unknown_field` |
| 选择器非法（§4.2 的每一条） | 400 | `invalid_argument` | 见 §4.2 |
| 目标策略不存在 | 404 | `workflow_not_found` | `policy_key` |
| `from_policy_key` 不存在 | 404 | `workflow_not_found` | `policy_key` + `source: "filter"` |
| 显式 id 查无此 Issue（任一） | 404 | `story_not_found` | `issue_id`（**不**静默跳过：typo 的名单是「你的集合本身错了」） |
| 项目不存在 / 非成员不可见（过滤模式） | 404 | `project_not_found` | `project_id` |
| 权限不足（见 §4.6） | 403 | `forbidden_role` | 既有 `_verify_workflow_manage` 口径 + `project_id` |
| `If-Match` ≠ 目标策略当前 revision | 409 | `version_conflict` | `current_revision: <目标策略 revision>` |
| 目标策略坏配置（`PolicyError`） | 400 | `invalid_workflow_config` | 策略的 `reason`（`unknown_from_status` / `dangling_role` / `workflow_policy_unreachable` …） |
| 老库缺 `workflow_*` 表 | 500 | `internal_error` | `missing_tables` |

**跳过并报告**（200，`skipped[]` 带 `reason`，其余照写）：按下面顺序取**第一个**命中的原因。

| 顺序 | 条件 | `reason` |
|---|---|---|
| 1 | `archived_at IS NOT NULL` 或 `status == "archived"` | `archived` |
| 2 | `workflow_policy_key == target` | `already_on_target_policy` |
| 3 | `status ∉ reachable_statuses(target)` | `status_not_in_target_policy` |

- 过滤模式下**未被选择器命中**的 Issue（不同 `from_policy_key` / 不在 `status` 过滤里 /
  不同类型）**不出现在** `matched` / `skipped` 里（它们不是「被拒绝」，是没被选中）。
- 过滤模式**不**选已归档 Issue？**选**（它们满足 `project_id` + `from_policy_key`），只是
  落到第 1 条跳过并报告 —— 这样操作者能看到「还有 2 个归档的也在这列上」，而不是以为漏了。
- `applied == 0`（全被跳过或 `matched == 0`）⇒ 200、`changed=false`、**不写事件**（与
  「同值 ⇒ `changed=false` 不写事件」同一纪律）；`skipped[]` 就是回答。

### 4.5 原子性、并发与事务

- 整个命令一个 `_transaction(conn, path=path)`（`BEGIN IMMEDIATE`）：读目标策略 → 校验 →
  选行 → 分类 → 逐行写 → 写事件 → 幂等收尾，同进同退。任一写失败（含 CAS 落空）⇒ 整笔
  `ROLLBACK`，**零写入**（`_BackfillAbort` 式：返回失败结果，不吞异常）。
- 行级写：`UPDATE issues SET workflow_policy_key = ?, revision = revision + 1,
  updated_at = datetime('now','localtime') WHERE id = ? AND revision = ?`；`rowcount == 0`
  ⇒ 整批失败（409 `version_conflict`，`issue_id` 点名「判定后被改动」）。
- 选择与写入在**同一事务**里（`BEGIN IMMEDIATE` 已拿到写锁）：「dry-run 数 83、真跑变 79」
  只会发生在两次请求之间；同一次请求里选择集不会被并发写者插队改掉。
- 并发语义：其他写者（改状态、改 `reviewer_uid`、改绑定）在读目标策略与本批写之间会被
  SQLite 写锁排队；`revision + 1` 会让拿旧 `If-Match` 改这些 Issue 的后续请求得到 409 ——
  这是乐观锁应有的结果（Issue 的策略真的变了），写进文档不算「意外副作用」。
- **规模**：过滤模式的上界是该项目的 Issue 数；一个事务里 N 行 UPDATE + N 条事件。SQLite
  单事务几千行是常态量级（`backfill_task_keys` 同形）。超过这个量级不在本设计内
  （§十一 风险里记）。

### 4.6 权限（逐项目 · `workflow:manage`）

- `workflow:manage` = 项目 `maintainer` / `owner`（含持该角色的智能体）——**不新增权限档**，
  复用 `commands.WORKFLOW_ACTION_MANAGE` 与 `_verify_workflow_manage`。
- **过滤模式**：`_verify_workflow_manage(credential, work, now_ms=now, project_id=project_s)`
  —— 判一次（与 `set_project_workflow_binding` 同一行）。
- **显式 id 模式**：先读所有 id 的 `(id, project_id)`，对**每个**出现的 project 逐个调用
  `_verify_workflow_manage(..., project_id=pid)`；**任一**不足 ⇒ 403 `forbidden_role`
  （带那个 `project_id`）、**零写入**。
  - 为什么不沿用「全局配置不传 `project_id`（任意项目 maintainer 即可）」：那个口径是为
    **全局资源**（状态 / 角色 / 策略目录）设的；Issue 是**项目资源**。沿用就成了「在 A 项目
    是 maintainer 就能改 B 项目的 Issue」—— 跨项目越权，不接受。
  - 同理**不**让 `issue_ids` 模式绕过项目可见性：看不见的 Issue（非成员）⇒ 与其它写路径
    同口径 404 `story_not_found`（不区分「不存在」与「看不见」）。

### 4.7 审计事件

- **每个被改的 Issue 一条** `issue.workflow_policy_changed`：
  - `resource_type = "issue"`，`resource_id = issue_id`，`project_id = <Issue 的项目>`；
  - `before_rev = <旧 revision>`，`after_rev = <新 revision>`；
  - payload：`from_policy_key` / `to_policy_key` / `status`（当前状态，判断依据）/
    `reason` / `actor`；`_emit` 另带 `request_id` / `idempotency_key` /
    `effective_uid`（代理场景）。
- **不写批级事件**：一批 = 同 `request_id`（或同 `idempotency_key`）的那些行；要按批读就
  `GET /v1/projects/{id}/events?types=issue.workflow_policy_changed` 之后按 `request_id` 分组。
  只在库里加一条「batch 行」会造出第二套账，也让 Issue 自己的时间线看不到「谁把我的策略换了」。
- 跳过的 Issue 不写事件（没变）；`applied == 0` 不写事件；`dry_run` 不写事件。
- 不新增 action 名进事件自动化目录（`automation_events` 的 trigger 目录本来就不含
  `workflow.*` 与 `issue.workflow_policy_changed` —— 本轮不改目录）。

### 4.8 幂等与重放

- 命令名 `rebind_issue_policies`；`_idem_guard` 占位 → 成功 `_idem_finish` 回写 200 响应。
- `body` 哈希含全部选择器字段 + `dry_run` + `policy_key`（路径）。
- **`dry_run=true` 不登记幂等**：命令里 `if dry_run:` 直接返回计划（不进 `_idem_guard`）——
  否则「先 dry-run 数数，再真做」用同一把 `Idempotency-Key` 会被重放成「只读的那次」，
  是真跑却什么也没写。dry-run 本来是只读，重放无害。
- 重放（真跑）：返回**原响应**（含原 `applied` 数），不产生第二轮写入与事件；status code
  原样。注意：重放体里的 `applied` 是「第一轮写的」，不是「这次又写了」——契约 description
  写明，测试断言「重放后行数与事件数不变」。
- 用**新** key 再跑一次同一过滤选择器：`matched == 0`（旧 key 上已经没人了）⇒ 200
  `changed=false`、`planned=0`、`items=[]` — 安全的重跑，不重复写。

### 4.9 CLI 形状

```
shepherd workflow policy rebind-issues <target_key> --reason <text>
      ( --project <project_ref> --from-policy <key> [--status s1,s2] [--issue-type story|bug]
                                         [--business-line <key>]
      | --issue-id <id> [--issue-id <id> ...] )
      [--dry-run] [--if-match <N>] [--as <uid>] [--db <path>] [--json]
```

- `<target_key>` 位置参数 = 目标策略（与 API 路径同义）；`--reason` 必填。
- 两种选择器与 API 一一对应：`--project` + `--from-policy`（`--project` 接受项目 id 或
  项目名，与其它 CLI 同；`--status` 逗号分隔）；或重复 `--issue-id`。二者混用 ⇒ 退出 2。
- `--dry-run` 打印计划（`matched` / `planned` / `skipped_counts` + 前若干行明细），**不写**
  任何东西；`--if-match` 是目标策略 revision，省略时**先读当前值再用**（与
  `automation update --if-match` 同一口径「读一版、改一版」）。
- `--as`：过滤模式可省（项目里恰好一个 owner 时用它，`_sole_owner_uid_on`）；显式 id 模式
  跨项目无唯一猜法 ⇒ 必填（缺 ⇒ 退出 2 并提示）。
- 输出（非 `--json`）：`rebound 83 issues → custom_flow (policy rev 3); skipped 34
  (status_not_in_target_policy 34)`；`--json` 打印完整响应体；失败走 `_fail(result)` 退出 1；
  参数非法退出 2。

### 4.10 读面与可观测性

**已有的读面自动生效**（不改 schema，验收要逐条断言）：

1. `GET /v1/issues/{issueId}/workflow` → `workflow_policy_key` 已是新 key，
   `policy.policy_key` / `policy.transitions` 来自目标策略，`available_transitions` 按
   **新策略**对当前状态给边（跳过的那些状态天然不会出现在这里，因为它们根本不在节点集里）。
2. `GET /v1/issues/{issueId}/events` → `issue.workflow_policy_changed` 落在该 Issue 的时间线
   （`story_events` 按 `resource_type in (issue, story, task)` 取，所以 `resource_type="issue"` 命中）。
3. `GET /v1/projects/{projectId}/events?types=issue.workflow_policy_changed` → 按 `request_id`
   分组即一批；`next_after` 游标语义不变。
4. `GET /v1/workflow` → 克隆出来的策略以 `builtin=false, revision=1` 出现在 `policies`；
   被重绑的 Issue 不改变目录（目录是全局配置，不按项目过滤）。
5. `GET /v1/issues/{issueId}` 的 `workflow_policy_key` 投影（`reads._workflow_policy_key_of`）
   同样反映新值。

**新增的绑定漂移块 `existing_issues`**（`#511` Expected #3 的落点）：

```
existing_issues = {
  "matched": 117,            # 本项目非归档 Issue 里，按当前绑定解析「胜出的是本行」的数量
  "on_policy": 0,            # 其中 workflow_policy_key 已等于本行 policy_key
  "on_other_policy": 117,    # 其中仍停在别的 key 上（绑定变更不追溯他们）
  "by_policy": [ {"policy_key": "default", "count": 117} ]   # 按 count 降序、key 升序
}
```

- 形状**两处同源**：`PUT /v1/projects/{projectId}/workflow-bindings` 的 200 响应新增
  `existing_issues`（刚写的那一行，`changed=true/false` 都算）；`GET /v1/projects/{projectId}/workflow-bindings`
  的每个绑定行新增同形 `existing_issues`（派生，不落库）。
- 计算规则（唯一真源）：把 `resolve_policy_key` 的绑定循环提成
  `workflow_config.resolve_binding_row(conn, project_id, issue_type, business_line_key) ->
  row | None`（`resolve_policy_key` = 取该行 `policy_key`，没有就 `default`）；对项目里
  **非归档** Issue 逐条解析，胜出行的 `(issue_type, business_line_key, policy_key)` 与本行
  相等的计进 `matched`。`put` 路径按新写入的行算（写后读）；`get` 路径按库内行算。
- 规模与开销：一次扫描该项目的 Issue（投影 4 列：`id, type, business_line_key,
  workflow_policy_key`），在内存里按 `binding_priority` 的 4 个候选对查表 —— 不落库、
  不加索引、不加迁移；项目 Issue 数量级是百 / 千，与既有列表查询同量级。**不加**
  `issues(project_id, workflow_policy_key)` 索引（那要迁移；真到了需要就按既有迁移纪律另开卡）。
- 语义边界写进契约：`existing_issues` 是**派生快照**，随 Issue 的状态 / 策略变化而变，
  不是账本；`on_other_policy > 0` 就是「绑定是 forward-only」的可观测证据，要不要重绑是人的
  决定（`#511` 不要求自动重绑绑定变更）。

> 说明：本轮**不**给 `GET /v1/projects/{projectId}/issues` 加 `workflow_policy_key` 列表过滤
> 参数 —— 那要动 SQL 游标 scope（换过滤条件旧游标失效）与一整套分页断言，是独立的一块；
> 需要枚举「还停在旧 key 上的 Issue」时，`rebind-issues` 的 `dry_run` 响应里的 `items` /
> `skipped` 已经把命中集全列出来了。

---

## 五、权限 · 头 · 幂等 · reason 统一矩阵

| 维度 | 克隆（M1） | 重绑（M2） |
|---|---|---|
| 路由 | `POST /v1/workflow/policies/{policyKey}/clone` | `POST /v1/workflow/policies/{policyKey}/rebind-issues` |
| 命令名（幂等命名空间） | `clone_workflow_policy` | `rebind_issue_policies` |
| 权限 | `workflow:manage`，全局口径（`_verify_workflow_manage` 不传 `project_id`，与 `create_workflow_policy` 同一行） | `workflow:manage`，**逐项目**：过滤模式按 `project_id` 判一次；显式 id 按每个 project 判 |
| `If-Match` | `rev=0`（新建） | 目标策略当前 `revision` |
| `Idempotency-Key` | 必填；`_idem_guard`；重放回 201 原体 | 必填；`_idem_guard`；重放回 200 原体；**dry-run 不登记** |
| `reason` | 必填（`_require_reason`）；进事件 payload | 必填；进每条事件 payload |
| 同值 / 无变更 | 不适用（总有新行） | `applied == 0` ⇒ 200 `changed=false`，不写事件 |
| 审计 | 1 条 `workflow.policy_changed`（`operation="clone"`） | N 条 `issue.workflow_policy_changed`（N = `applied`） |
| 成功状态码 | 201 | 200 |
| 结果白名单 | `policy, revision, changed, cloned_from, cloned_from_revision` | `policy_key, policy_revision, dry_run, matched, planned, applied, changed, skipped_counts, skipped, items` |
| CLI | `shepherd workflow policy clone` | `shepherd workflow policy rebind-issues` |

两处共用的既有纪律（不新造）：`_require_workflow_write_headers`（两个头都必填、缺头 400）、
`_verify_workflow_manage`（`workflow:manage` = maintainer / owner，含智能体；`developer` /
`reporter` ⇒ 403 `forbidden_role`）、`_require_reason`（缺 ⇒ 400 `reason_required`）、
`_expected_revision_or`（不符 ⇒ 409 `version_conflict`）、`_idem_guard` / `_idem_finish`、
`_workflow_event` / `_emit`（`domain_events` 只增）、`_precondition`（缺表显式失败）。

---

## 六、迁移与旧数据兼容

- **不需要迁移**：不新建表、不新增列、不新增索引、不加 schema 版本（flow 迁移最大号仍
  是现状那个；`migration-baseline` 不改）。克隆写的是 062 已有的
  `workflow_policies` / `workflow_transitions` / `workflow_transition_roles`；重绑写的是
  062 已有的 `issues.workflow_policy_key` / `issues.revision`；审计走既有 `domain_events`；
  幂等走既有幂等表。
- **没有回填**：存量 Issue 的 `workflow_policy_key`（062 已回填为 `default`）保持原样；
  绑定变更不自动重绑（`existing_issues` 只是把数字摆出来）；克隆不自动绑定。
- **旧库（062 之前）**：两条新命令都登记进 `commands._REQUIRED_TABLES`，缺表时走
  `_precondition` 显式失败（500 `internal_error` + `missing_tables`），与既有
  `create_workflow_policy` 同口径 —— 不静默绕过、不半写。
- **旧数据形态兼容**：`issues.workflow_policy_key` 为空串 / NULL 的历史行按既有读口径
  （`policy_key_of` 回落 `default`）归入 `default`；过滤模式按**存储值**匹配
  `from_policy_key`（`COALESCE(NULLIF(TRIM(workflow_policy_key), ''), 'default') = ?`，
  与读侧同一口径，不会漏掉老行）。
- **无新配置键、无新环境变量、无新依赖**；不加 ADMIN/权限档；不改任何既有读面响应字段
  （只**新增** `existing_issues`）。
- **契约是新增不是修改**：`docs/contracts/api-v1.yaml` 加 2 条路径 + 4 个 schema
  （`WorkflowPolicyCloneInput` / `WorkflowPolicyCloneResult` /
  `WorkflowIssuePolicyRebindInput` / `WorkflowIssuePolicyRebindResult`）+
  `ProjectWorkflowBinding` / `ProjectWorkflowBindingResult` 各加一个 `existing_issues`
  字段（可选字段，老客户端忽略即可）。操作计数 `196 → 197 → 198`（§8.3 的同步点）。

---

## 七、与 #510 的边界（明确不在本设计内）

`#510` 说的是：`#407` 把迁移矩阵做成数据之后，**门禁层**那几条判定仍然写死在代码里 ——
`issue_gates.require_deciders`（`reviewer_uid_required` / `qa_uid_required`）、
`issue_gates.authorize_decider`（`self_review` / `self_qa` / 独立性）、
`status_policy.role_assignee`（`reviewer` / `qa` 槽位无回落）。那是**另一层**：在角色矩阵已经
放行之后才跑的守卫。

本设计**不动**它们，逐条说明边界：

1. **克隆只拷策略行与迁移边 / 角色矩阵**。策略 schema 上没有门禁字段；`review_required` /
   `qa_required` 是项目列、`issue_gates` 是 Issue 级行，都不在 `workflow_policies` 里 ⇒ 克隆
   既不会也不能「顺手拷门禁配置」。
2. **重绑只改 `workflow_policy_key`（+ `revision` / `updated_at`）**。不改
   `reviewer_uid` / `qa_uid` / `verifier_uid` / `assignee` / `status` / 时间戳列 / 归档列 /
   `issue_roles`；不重新跑门禁、不补判定人、不做独立性检查。
3. **可迁判据是纯结构判据**（§4.3）：不调 `issue_gates.*`、不调 `actions_for_row`、
   不看 `executable`。gate decider 的参数化（`decider_fallback` / `review_independence`）如果
   将来要落到策略上，是**对 `workflow_policies` / `workflow_transitions` 的 schema 扩展** ——
   那时才第一次需要迁移，并且要重新定义「克隆要拷哪些新字段、重绑要不要按新判据筛」。
   **本设计不预设那个形状**（不预留字段、不预留 payload 键）。
4. **组合效应要说清**（风险，见 §十一）：重绑到一个「`allowed_roles` 更严」的策略后，若目标
   策略要求 `reviewer` 而 Issue 的 reviewer 槽位空着，Issue 可能在 Gate 层被
   `reviewer_uid_required` 拦住 —— 这是 `#510` 的现状行为，不是重绑的缺陷；本设计不负责
   修它，也不在重绑时提前判它（提前判会把「动态运行期状态」混进「结构可迁性」，导致该迁的
   被跳掉）。
5. 依赖方向：`#510` 与本设计**互不阻塞**。本设计落地后，`#510` 若要加策略字段，需要复用
   本设计的克隆语义（新字段要不要拷）与重绑判据（新判据要不要筛）—— 那两条规则在本文里是
   明写的，照着扩展即可。

**0.8.3 更新（#510 M1 落地）**：`#510` 采用「配置落在 workflow policy」方案，迁移 074 给
`workflow_policies` 加了 `review_decider_mode` / `qa_decider_mode`（默认 `independent`
= 0.8.2 行为）与 `issue_gate_results` 的三个审计列。因此：

- **克隆语义更新**：克隆现在**逐字拷贝**源的 `gate_deciders`（`self_ok` 拷成 `self_ok`；
  缺列老库读 `independent`）。上面 §3.2 的「不拷门禁」只指门禁 **on/off** 开关
  （`review_required` / `qa_required` / `issue_gates` 仍不在策略 schema 里）；策略自身的
  门禁判定人模式属于策略内容，克隆不拷就是静默丢配置。
- **重绑判据不变**：仍是「当前状态 ∈ 目标策略可达节点集」的纯结构判据，不判门禁 / 不补
  槽位 / 不改状态；重绑到 `self_ok` 策略只改变该 Issue 后续未判定门禁的判定人语义
  （详见 `work-item-status-and-roles.md` §8.17）。
- **操作数不变**：仍 199（只扩 schema，不新增 HTTP 操作）。

---

## 八、实现拆分（M1 / M2）与改动清单

### M1 —— 克隆（只加一条写命令 + 一个端点 + 一个 CLI 动词）

| 文件 | 改动 |
|---|---|
| `src/shepherd/flow/commands.py` | 新 `clone_workflow_policy(credential, *, source_policy_key, policy_key, name, reason, expected_revision, request_id, idempotency_key, conn=None, path=None, now_ms=None)`；`_REQUIRED_TABLES["clone_workflow_policy"] = (workflow_policies, workflow_statuses, workflow_roles, workflow_transitions, workflow_transition_roles, domain_events)`；复用 `_validate_policy_payload` / `_write_policy_transitions` / `_workflow_event` / `_idem_guard` / `_idem_finish` |
| `src/shepherd/flow/workflow_config.py` | 读源：`policy_view` → dict 复用（源坏配置由 `_validate_policy_payload` 报）；无新表 / 无新列 |
| `src/shepherd/api/app.py` | `RouteSpec("POST", "/v1/workflow/policies/{policyKey}/clone", "clone_workflow_policy", body_required=True)`；`_clone_workflow_policy(request, credential)`；`_WRITE_HANDLERS["clone_workflow_policy"]`；`_WORKFLOW_POLICY_CLONE_RESULT_FIELDS` |
| `docs/contracts/api-v1.yaml` | 新路径 + `WorkflowPolicyCloneInput` / `WorkflowPolicyCloneResult`；操作数 196 → 197 |
| `src/shepherd/cli.py` | `workflow` 子命令族 + `_workflow_command(args)`（`policy clone`）；`--as` / `--db` / `--json` |
| `docs/README.md` | 契约操作计数 `196 个操作` → `197 个操作`（M2 再 → `198`） |
| `tests/test_api_identity_directory.py` | 契约操作总数断言 `196` → `197`（**同步点**，见 §8.3） |
| `tests/`（新） | `tests/test_workflow_policy_clone_rebind.py`：M1 段（§九 清单 1–14） |

### M2 —— 重绑 + 绑定漂移 + CLI + 文档

| 文件 | 改动 |
|---|---|
| `src/shepherd/flow/workflow_config.py` | `reachable_statuses(initial_status, transitions)`（从 `validate_reachability` 提出来，校验器改调它）；`policy_status_nodes(policy)`；`resolve_binding_row(conn, project_id, issue_type, business_line_key)`（`resolve_policy_key` 改调它）；`binding_drift(conn, project_id, binding_row)` |
| `src/shepherd/flow/commands.py` | 新 `rebind_issue_policies(...)`（含 `dry_run`、选择器解析、逐项目鉴权、跳过分类、单事务写入、`issue.workflow_policy_changed`）；`_REQUIRED_TABLES["rebind_issue_policies"]`；`set_project_workflow_binding` 结果多 `existing_issues` |
| `src/shepherd/api/app.py` | `RouteSpec("POST", "/v1/workflow/policies/{policyKey}/rebind-issues", "rebind_issue_policies", body_required=True)` + handler + `_WRITE_HANDLERS` + 白名单；`_WORKFLOW_BINDING_RESULT_FIELDS` 加 `existing_issues`；`_workflow_bindings` 读面每行加派生 `existing_issues` |
| `docs/contracts/api-v1.yaml` | 新路径 + 两个 schema；绑定 4 个 schema 加 `existing_issues`；操作数 197 → 198 |
| `src/shepherd/cli.py` | `workflow policy rebind-issues`（`--project` / `--from-policy` / `--issue-id` / `--status` / `--issue-type` / `--business-line` / `--dry-run` / `--if-match` / `--as` / `--db` / `--json`） |
| `docs/README.md` | 契约操作计数 → `198`；索引条目补「已落地」状态（照 0.8.0 那批的写法） |
| `docs/design/work-item-status-and-roles.md` | §8.15 指向本文 + §六 写接口补一行（已随本 PR 落地）；实现落地后把「未实现」改为「已落地」 |
| `docs/api-deploy.md` / `docs/releases/…` | 发布时按既有 release 章节补写（不在 M2 代码 PR 里） |
| `tests/test_api_identity_directory.py` | 操作总数断言 → `198` |
| `tests/` | `tests/test_workflow_policy_clone_rebind.py`：M2 段（§九 清单 15–40） |

### 8.3 实现时的同步点（漏一条就红）

1. **契约操作计数**：`tests/test_api_identity_directory.py` 里的 `== 196` 与
   `docs/README.md` 里 `contracts/api-v1.yaml` 那一条的「196 个操作」—— M1 改 197、M2 改 198
   （两处同一笔改）。
2. **契约一致性账本**：`tests/test_api_contract_conformance.py` 要求「契约操作 ==
   `served_operations()` ∪ `PENDING_WRITE_OPS`」且 `PENDING_WRITE_OPS` 是空集 ⇒ 新操作必须
   同时出现在 `RouteSpec` 表与 `_WRITE_HANDLERS`，且契约里写全（少一样都红）。
3. **结果白名单**：新响应字段（`cloned_from` / `cloned_from_revision` / `existing_issues` /
   `skipped_counts` …）必须进对应的 `_WORKFLOW_*_RESULT_FIELDS`，否则 `_command_result`
   会把它们滤掉（响应看着少字段，测试才发现）。
4. **`_REQUIRED_TABLES`**：两条新命令都要登记，否则老库上会变成「sqlite3 报缺表」的 500
   而不是 `_precondition` 的结构化失败。
5. **`docs/contracts/api-v1.yaml` 的 `ProjectWorkflowBinding` / `ProjectWorkflowBindingResult`**
   两处 `existing_issues` 与 `GET` / `PUT` 两个路径的 description 要一致口径（「派生快照，
   不落库」）。

---

## 九、测试清单

新文件 `tests/test_workflow_policy_clone_rebind.py`（复用 `tests/_api_world.py` 的 `World`
与 `tests/test_workflow_config_api.py` 的 `_call` 写法：`If-Match` 头、`Idempotency-Key`
头、`Authorization: Bearer`）。**每条判据都断言「写入后的库」与「响应体」两边**，不止
一边。

### Clone（M1）

1. 克隆内置 `default` ⇒ 201；新行 `builtin=0` / `revision=1`；`name` / `initial_status` /
   **14 条迁移边**逐字节相等（含 `allowed_roles` 的 16 条角色行、`allow_any_developer`、
   `require_reason`、`effect`、`transition_key`）；源 `default` 行与它的边、revision 一字未变。
2. 克隆自定义策略（改过 `allowed_roles` + 一条 `allow_any_developer=1` + 一条 `normal` 边）
   ⇒ 这些位逐条保留。
3. 响应体 `cloned_from` / `cloned_from_revision` / `revision=1` / `changed=true` 与白名单字段齐全。
4. 目标 key 已存在 ⇒ 409 `version_conflict`，`details.reason=duplicate_key`、
   `current_revision` = 现存行 revision；零写入（行数不变、无事件）。
5. 目标 key = `default` ⇒ 400 `invalid_workflow_config` / `reason=builtin_policy_immutable`。
6. 目标 key 形态非法（大写 / 1 位 / 含 `-`）⇒ 400 `invalid_workflow_config` /
   `reason=invalid_policy_key`。
7. 源不存在 ⇒ 404 `workflow_not_found`（`details.policy_key`）。
8. 源坏配置（直接改库造一条引用已软删状态的边）⇒ 400 `invalid_workflow_config`（带源策略
   的 `reason` + `source_policy_key`）；不产生新行。
9. 缺 `Idempotency-Key` / 缺 `If-Match` / `If-Match: rev=1` ⇒ 400 / 400 / 409
   （`current_revision=0`）；缺 `reason` ⇒ 400 `reason_required`。
10. body 多给 `transitions` 或 `initial_status` ⇒ 400 `invalid_argument` / `reason=unknown_field`。
11. 权限：`developer` / `reporter` ⇒ 403 `forbidden_role`；`maintainer` ⇒ 201；无凭据 ⇒ 401。
12. 幂等重放：同 key 同 body ⇒ 同一响应体（`revision=1`）、**只有** 1 行新策略 + 1 条事件；
    同 key 换 `policy_key` ⇒ 幂等冲突；失败后同 key 重试（如先给非法 key 再改对）⇒ 不是
    `idempotency_in_progress`（`_idem_guard` 释放占位）。
13. 审计：恰好 1 条 `workflow.policy_changed`，`resource_type=workflow_policy`、
    `resource_id` = 新 key、payload `operation="clone"` + `cloned_from` +
    `cloned_from_revision` + `revision=1`、`actor` = 调用者；源策略无事件。
14. 克隆不产生副作用：`project_workflow_bindings` 行数不变、`issues.workflow_policy_key`
    全表不变、`workflow_role_presets` 不变。
15. CLI：`shepherd workflow policy clone default --key c1 --name X --reason r --as <uid> --db <db> --json`
    ⇒ 退出 0 且输出含 `policy_key=c1`；缺 `--as` 退出 2；非 maintainer 退出 1（打印
    `forbidden_role`）；同参数重跑（新 key）⇒ 409 版本冲突退出 1。

### Rebind（M2）

16. 过滤模式 happy path：项目里 5 个 `default` Issue（`open` / `in_progress` … 全在目标节点集内）
    ⇒ `matched=5, planned=5, applied=5, changed=true`；5 行 `workflow_policy_key` 改掉、
    `revision +1`、`status` / `assignee` / `updated_at` 更新；`items` 5 条且 `revision` 是新值。
17. 跳过：1 个 Issue 停在目标策略没有的 `reviewed` ⇒ `matched=5, planned=4, applied=4`；
    `skipped` 1 条 `reason=status_not_in_target_policy`（含 `status` / `current_policy_key`）；
    那一行的 `workflow_policy_key` 与 `revision` **未动**。
18. 已就位：显式名单里含 1 个已在目标策略的 Issue ⇒ `skipped` `already_on_target_policy`。
19. 已归档：`archived_at` 非空（或 `status='archived'`）⇒ `skipped` `archived`；
    过滤模式会选中它们并报告（不是「没出现」）。
20. 跳过原因优先级：一个既归档又在旧 key 的 Issue ⇒ 归 `archived`（表 1 优先）。
21. 过滤条件的生效与不命中：`status=[...]` 只选该些状态（其它状态的 Issue 不出现在
    `matched` / `skipped` 里）；`issue_type` / `business_line_key` 同理；过滤模式只选
    `from_policy_key` 匹配的行（`COALESCE(NULLIF(…,''),'default')` 口径含空串老行）。
22. 显式名单：跨两个项目各 1 个 ⇒ 都写；`items` 两条、两条事件各带自己的 `project_id`。
23. 显式名单里有查不到的 id ⇒ 404 `story_not_found`（`details.issue_id`）；零写入（含另
    一个合法 id 也没写）。
24. 权限：过滤模式里 `developer` ⇒ 403 `forbidden_role` 零写入；显式名单跨两项目、调用者
    只在其中一个项目是 maintainer ⇒ 403（带那个 `project_id`）且**两个项目都零写入**。
25. 目标策略不存在 ⇒ 404 `workflow_not_found`；`from_policy_key` 不存在 ⇒ 404
    `workflow_not_found`；目标策略坏配置（改库造坏边）⇒ 400 `invalid_workflow_config` 零写入；
    过滤模式项目不存在 ⇒ 404 `project_not_found`。
26. 选择器非法矩阵（逐条 400 `invalid_argument` + `details.reason`）：两种模式混用、
    两者都没给、只给 `project_id`、`status` 却没进过滤模式、`issue_ids: []`、501 个 id、
    重复 id、`issue_type: "*"`、`business_line_key: "*"`、未知 `status`。
27. 头与 If-Match：缺 `Idempotency-Key` / 缺 `If-Match` ⇒ 400；`If-Match` = 目标策略
    旧 revision（策略先被 PATCH 过）⇒ 409 `version_conflict` `current_revision` = 新
    revision、零写入；缺 `reason` ⇒ 400 `reason_required`。
28. dry-run 等价性：同一选择器先 `dry_run=true` 再真跑（两次都 `If-Match` 同一策略 rev）
    ⇒ `planned == applied`；dry-run 后库零改动（`workflow_policy_key` / `revision` / 事件数
    / 幂等表都不动）、`changed=false`、`applied=0`、`skipped` 与真跑同形。
29. dry-run **不登记幂等**：同一个 `Idempotency-Key` 先 dry-run 再真跑 ⇒ 真跑真的写了
    （`applied > 0`），不是重放成 dry-run 响应。
30. 幂等重放：同 key 同 body 重放 ⇒ 原响应（`applied` 原值）、事件数不增、行 revision 不
    再涨；同 key 换 body ⇒ 冲突；换新 key 重跑同一过滤选择器 ⇒ `matched=0`、`changed=false`、
    `items=[]`。
31. 审计：`applied=N` ⇒ 恰好 N 条 `issue.workflow_policy_changed`，`resource_type=issue`、
    `resource_id` 对应、`project_id` 对应、`before_rev`/`after_rev` = Issue revision 前后值、
    payload 含 `from_policy_key` / `to_policy_key` / `status` / `reason` / `actor`；
    同批共享 `request_id` / `idempotency_key`；`applied=0` ⇒ 0 条。
32. 行级 CAS 反证：命令内部以桩强制一行 `UPDATE` 落空（或并发改一行 revision）⇒ 整批
    ROLLBACK：**没有任何一行**被改、事件 0 条（`git worktree` 不需要，用直接改库 + 单测注入）。
33. 读面：重绑后 `GET /v1/issues/{id}/workflow` 的 `workflow_policy_key` / `policy` /
    `available_transitions` 按新策略给；`GET /v1/issues/{id}/events` 能看到
    `issue.workflow_policy_changed`；`GET /v1/projects/{id}/events?types=issue.workflow_policy_changed`
    能按 `request_id` 分组。
34. 绑定漂移块：`PUT /v1/projects/{id}/workflow-bindings`（把 `*`×`*` 从 `default` 改成
    目标策略）⇒ 响应 `existing_issues = {matched: 117, on_policy: 0, on_other_policy: 117,
    by_policy: [{policy_key: "default", count: 117}]}`；重绑其中 83 个后再 GET ⇒
    `on_policy: 83, on_other_policy: 34`（34 个是被跳过的那些）；`changed=false` 的 PUT 也
    带同一块。
35. 绑定优先级回归：`resolve_binding_row` 抽出来后，既有 `exact×exact > exact×* > *×exact >
    *×* > 默认` 矩阵测试全绿（含「多行同时匹配时胜出行是哪一行」的断言 —— 这是新
    helper 的判据，不只是 `policy_key` 值）。
36. 可达节点集：`reachable_statuses` 对 `default`（14 条边）⇒ 7 个内置状态；对只到
    `in_progress` 的策略 ⇒ 不含 `done`；`validate_reachability` 的既有拒绝用例（引用不可达
    状态 ⇒ 400）全部仍然红（抽函数不能把校验抽松）。
37. CLI：`shepherd workflow policy rebind-issues custom --project prj --from-policy default
    --reason r --dry-run --as <uid> --db <db> --json` ⇒ 退出 0 且库零改动；去掉 `--dry-run`
    ⇒ 真写；混用 `--project` 与 `--issue-id` ⇒ 退出 2；`--project` 用**项目名**也能解析。
38. 契约一致性：`contract_operations()` 含两条新操作；`routed_operations()` /
    `served_operations()` 对齐（conformance 既有测试直接覆盖，不用新写）。
39. 老库：缺 `workflow_policies` 表的库上两条命令 ⇒ 500 `internal_error` + `missing_tables`
    （不是裸 sqlite3 异常）；`issues.workflow_policy_key` 起表时无该列的老库 ⇒ `_precondition`
    先报。
40. 零副作用：重绑不改 `issue_roles` / `reviewer_uid` / `qa_uid` / `verifier_uid` /
    `assignee` / `status` / `resolved_at_ms` / `archived_*`（逐列断言值不变）。

### 回归（两条命令都不该碰的）

- `tests/test_workflow_config_api.py`（41 条）全绿 —— 既有配置读面 / 写面 / 校验族 /
  绑定优先级 / 权限 / 幂等一字不改。
- `tests/test_workflow_foundation.py`、`tests/test_workflow_config_doctor.py`、
  `tests/test_status_policy.py`、`tests/test_api_contract_conformance.py` 全绿。
- `python -m shepherd.locales check`（无新用户面文案进 locale？CLI 提示是硬编码中文/英文
  混排，照现有 `workflow` 相关 CLI 的习惯；如新增 `locales/` 键要 en/zh 同步）。

---

## 十、验收标准

**设计文档（本 PR）**

- 文档含明确的**决策**（§二 决策表 D1–D18，逐条有理由与否掉的做法）、**验收**（本节）、
  **风险**（§十一）、**实现拆分 + 测试清单**（§八 / §九）；
- `bash scripts/check-docs.sh` 通过（本文的相对链接全部可解析；`docs/README.md` 索引与
  `docs/design/work-item-status-and-roles.md` 的反向链接都指向存在的文件）；
- 单 commit、docs-only、commit message 合规（`docs(design): …` + `Refs #511`），
  `bash scripts/dev-preflight.sh push --base origin/main` 通过。

**M1（克隆）** —— 满足即关：

- `POST /v1/workflow/policies/{policyKey}/clone` 存在、进契约与 `_WRITE_HANDLERS`；
  `default` 可克隆，结果 14 条迁移边 / 16 条角色行逐字等于源；新行 `builtin=0, revision=1`；
  源策略零改动。
- 冲突 / 命名：重复 key ⇒ 409 `duplicate_key`；`default` ⇒ 400 `builtin_policy_immutable`；
  非法 key ⇒ 400 `invalid_policy_key`；缺头 / 缺 reason / 未知字段 ⇒ 400。
- 坏源 ⇒ 400、零写入（不洗坏配置）。
- 幂等重放不产生第二行 / 第二条事件；失败不占住 key。
- 审计 1 条 `workflow.policy_changed`（`operation="clone"` + `cloned_from` +
  `cloned_from_revision`）。
- CLI `shepherd workflow policy clone` 可用；契约操作数 197 同步。
- §九 清单 1–15 全绿；`tests/test_workflow_config_api.py` 不回归。

**M2（重绑 / 漂移 / CLI / 审计 / 文档）** —— 满足即关：

- `POST /v1/workflow/policies/{policyKey}/rebind-issues` 两种模式可用；`dry_run` 的
  `planned` 与真跑 `applied` 相等，dry-run 零副作用且不登记幂等。
- 跳过 vs 失败按 §4.4 判定表逐条可复现：`archived` / `already_on_target_policy` /
  `status_not_in_target_policy` 跳过并报告；id 不存在 / 权限不足 / 策略缺失或坏 / 头或选择器
  非法 ⇒ 整批拒绝、零写入。
- 原子性：任一写失败整笔回滚（0 行改、0 事件）；行级 CAS。
- 权限逐项目：显式名单跨项目时逐项目校验 `workflow:manage`，任一不足 ⇒ 403 + 零写入。
- 审计 N 条 `issue.workflow_policy_changed`（N = applied），同批共享 `request_id`。
- `existing_issues` 漂移块在 `PUT` 与 `GET` 两处同形且数值正确（`on_policy` 随重绑变化）。
- CLI `shepherd workflow policy rebind-issues` 可用（含 `--dry-run` / `--project` 名称解析 /
  `--json`）；契约操作数 198 同步。
- §九 清单 16–40 全绿；既有 workflow / 契约一致性 / 策略校验测试不回归。

---

## 十一、风险、未决与明确不做

### 11.1 风险

1. **重绑后「角色没跟上」**：目标策略的 `allowed_roles` 可能要 `reviewer` / `qa`，而 Issue
   的 `issue_roles` 是创建时按旧策略 / 预设填的 ⇒ 重绑后 `available_transitions[].executable`
   可能全是 `false`，直到人补角色。**不**在重绑里自动套预设（那会静默改角色分配，且预设按
   业务线、不按策略）。缓解：`GET /v1/issues/{id}/workflow` 已经把 `executable` /
   `role_states` 摆出来；文档写明「重绑只换策略，不补角色」；`dry_run` 的 `items` 可以先看名单。
2. **大批量单事务**：过滤模式一个事务里 N 行 UPDATE + N 条事件会占住写锁。上界是「一个项目的
   Issue 数」；当前样例量级是 117。缓解：先 `dry_run`；真要几千行时按 `issue_ids` 分批
   （500/批），或用 `--status` 过滤切小。超过量级的需求不在本设计内（要另说）。
3. **重绑 bump revision ⇒ 并发编辑者 409**：正在编辑这些 Issue 的调用方（拿旧 `If-Match`）
   会得到 409 `version_conflict`。这是乐观锁应有行为（Issue 的策略真的变了），但要在
   release 说明里写明。
4. **过滤模式的 `from_policy_key` 语义**：必须写对「旧 key」。写成别的 key ⇒ `matched=0`
   `changed=false`（不报错，因为「那列上没人」是合法状态）。缓解：`dry_run` + 响应里的
   `matched`；`existing_issues` 漂移块给出「还在旧 key 上的数量」作为交叉核对。
5. **克隆后的同名 / 近似策略**：`name` 必填但**不**做唯一性校验（既有 `name` 本就不唯一）
   ⇒ 目录里可能出现两个相似名字。缓解：文档建议 `--name` 写清差异；不改 `name` 的唯一约束
   （那是一条独立的产品决定，不在本设计内）。
6. **`existing_issues` 的读开销**：GET 绑定列表逐行算漂移 = 一次项目 Issue 扫描（内存里按
   4 个候选对查表）。项目 Issue 数在百 / 千量级时可接受；不加索引、不加迁移。真出现性能
   诉求（例如项目上万 Issue）再谈索引（要迁移）或改成分页 / `include=drift` 开关。

### 11.2 未决 / 留待后续

- **绑定变更后自动重绑**：本设计**不做**（`#511` 只要求「报告还有多少留在旧 key」）。自动
  重绑会带来「跳过集要不要重试 / 要不要提示」的一整套状态，属于另一个决策。
- **`GET /v1/projects/{id}/issues?workflow_policy_key=` 列表过滤**：本轮不做（要动游标
  scope 与分页断言）；枚举靠 `rebind-issues` 的 `dry_run` 响应或 `existing_issues` 漂移块。
- **克隆的源版本钉死**（`source_revision` 入参）：本轮不做 —— 任何合法源版本都是合法模板，
  响应与审计如实记 `cloned_from_revision` 已足够。真需要「必须基于 v3」时再加（加一个可选
  字段 + 409，向后兼容）。
- **策略的删除 / 归档**：本设计不涉及（`workflow_policies` 今天没有 delete 端点）；有删除
  能力之后「指向已删策略的 Issue 怎么重绑」要另说。
- **重绑的 `issue_ids` 上限 500 是否可配**：不引入配置键（`#521` 那类「可配置上限」需求
  不在本卡）；先用常量 `MAX_REBIND_ISSUE_IDS = 500`（`tools/` 之外的命令层常量）。

### 11.3 明确不做

- 不做 `clone_from` 混进 `POST /v1/workflow/policies`（§3.8）；
- 不做「批量新建策略」「策略模板库」「跨实例导入导出」；
- 不做自动克隆 / 自动绑定 / 自动重绑（全部显式动作 + 审计）；
- 不做 `workflow` CLI 的其它动词（`policy list` / `status` / `role` / `preset` 的 CLI 面
  留给另一张卡）；
- 不做 `#510` 的 gate decider 可配置化，不在策略 schema 上预留门禁字段（0.8.3 起由 #510
  另行扩展：迁移 074 + `gate_deciders`，见 §七「0.8.3 更新」）；
- 不做策略删除 / 归档；不做 Issue 列表的 `workflow_policy_key` 过滤；
- 不改任何既有读面字段语义、不改 `resolve_policy_key` 的结果（只抽出 `resolve_binding_row`
  并让薄封装等价）。

---

## 十二、待确认（设计定稿时已按本节结论拍板）

> 本节记录「拍板前需要人定的岔路」与最终选择；后续如有推翻，改这里并改 §二的对应行。

1. **克隆形状**：独立端点 `POST /v1/workflow/policies/{policyKey}/clone`（而非在创建 body 里
   加 `clone_from`）—— **定案**（§3.8 的对比表）。
2. **克隆的 `If-Match`**：`rev=0`（目标新建），源版本只记 `cloned_from_revision` —— **定案**。
3. **重绑的 `If-Match`**：目标策略 revision —— **定案**（逐 Issue revision 在选择器模式下
   不可得；行级并发用 CAS）。
4. **可迁判据**：只判「当前状态是否在目标策略可达节点集内」，不判门禁 / 角色 / 可分派性 ——
   **定案**（判据与 `validate_reachability` 同源；运行期状态不混进结构判据）。
5. **权限**：重绑逐项目判 `workflow:manage`；克隆沿用全局口径 —— **定案**（§4.6）。
6. **跳过 vs 整批拒绝的边界**：结构性不可迁 / 已就位 / 已归档 = 跳过并报告；「名单写错 /
   权限不足 / 目标策略坏」= 整批拒绝 —— **定案**（§4.4）。
7. **绑定漂移块的形状**：`existing_issues{matched, on_policy, on_other_policy, by_policy}`
   派生不落库，`PUT` 与 `GET` 同形 —— **定案**（§4.10）。
8. **与 `#510` 的关系**：不在本设计内；不预留字段 —— **定案**（§七）。
