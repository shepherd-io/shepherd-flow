# 发布门禁契约 · release_gate 与 gate_token

> 状态：设计中（契约已冻结，尚未实现）
> 对应设计：[api-and-state-integrity.md](../design/api-and-state-integrity.md) §9
> 对应 schema：[state-integrity-schema.sql](state-integrity-schema.sql)（核心） + [release-gate-schema.sql](release-gate-schema.sql)（可选层）

---

## 零、隔离：装 ≠ 启用

门禁是**可选层**，与核心 schema 分开：

- `state-integrity-schema.sql` —— 纯增量（加列、加表、加索引），执行后对现有行为零影响
- `release-gate-schema.sql` —— 门禁表与触发器，执行后**仍不影响任何现有行为**

原因：触发器带 `WHEN EXISTS (SELECT 1 FROM gate_policy p WHERE p.enforce=1 AND p.project_id IN (NEW.project_id,''))`。`gate_policy` 空表时该子句恒为假，触发器不执行任何语句。

开关按项目生效，`project_id=''` 表示全局，但**不预置**。因此：

- 单独使用内核的实例：即使两个 schema 都执行了，归档与完成照旧
- 需要门禁的项目：插入一行 `gate_policy`，立即生效，不需要重启
- 回滚：`UPDATE gate_policy SET enforce=0`，一行 SQL

---

## 一、要解决的问题

当前与「完成 / 归档」相关的判定分散在多条路径上，各自的口径不同：

- 自动归档只检查创建归属与是否循环
- 待收口超时结算只检查有没有进度日志，会把未完成的 Story 归档
- 归档工具有闸门，只查「未完成」与「过新」两项
- 人类命令路径不经过完成判定

一旦再增加一条对外接口，就会多出第五条口径。**门禁必须先收敛成一个函数，否则每加一条路径就多一个漏洞。**

---

## 二、唯一入口

```
release_gate(story_id, action) -> GateResult
```

- `action` ∈ `complete` | `archive`
- `GateResult = {ok, blockers[], snapshot}`
- **纯读**，不写业务状态。通过时签发 `gate_token`

### blockers 编码（稳定枚举）

- `unfinished_phase` — 有阶段不是 done
- `unfinished_task` — 有任务不是 done
- `open_bug` — 存在未处理缺陷
- `missing_evidence` — 任务缺进度日志或交付证据
- `unverified_delivery` — 任务没有当前被认可的交付
- `superseded_delivery` — 曾通过但已被新交付顶替
- `pending_human_approval` — 有未决的人类审批
- `self_acceptance` — 验收人与交付人同 owner
- `revocation_incomplete` — 撤权未完成（含代码面）
- `dependency_unmet` — 收尾类任务的前置未完成

**返回全部 blockers，不是遇到第一个就停。** 修一个跑一次、再发现下一个，体验很差。

### 两个「非业务」编码：`gate_unavailable` / `check_error`

上面十项是**业务检查**，顺序即返回顺序。另有两个编码**刻意不在**枚举里 ——
它们表达的不是「Story 有问题」，而是「这一套/这一项没判出来」：

- `gate_unavailable` —— 库打不开（见下节）；
- `check_error` —— 已开闸项目上某一项 blocker 求值抛异常（2026-11 新增，见
  [design/release-gate.md](../design/release-gate.md) §二/§三）。

不放进枚举的理由相同：进枚举会改变默认 `checks` 的数量、返回顺序与
`snapshot.checked` 计数，把「跑不了」伪装成「跑过了」。两者出现时
`snapshot.blocker_codes` 里排在业务编码之后。

`check_error` 明细写进 `snapshot.errors = [{"check": "<业务编码>", "error_type":
"<异常类名>"}]`（键恒在，空列表 = 全部判出来了），日志等级 `logger.error`。

### 终态写入者必须自己问（2026-11 补丁）

Python 层有**两条**会写终态的路径，两条都在**写入方**问门禁，不在调用点问：

- `flow.db.archive_story()` —— 唯一归档出口（`action=archive`）。`update_story_status(id, 'archived')`
  只做转发，不再自己写 `UPDATE status='archived'`
- `flow.db.update_story_status(id, 'done')` —— 完成写入（`action=complete`）

触发器是「最后一道」，不是「第一道」：Python 层漏问时它兜底，但审计里看不出是谁漏的，
也挡不住「判库 ≠ 写库」。所以两个终态 status 同权，不能一个管一个不管。

---

## 三、gate_token 生命周期

- **签发**：只由 `release_gate()` 在 `ok=true` 时签发
- **内容**：`story_id` + `action`，5 分钟过期，一次性
- **消费**：推进状态的 UPDATE 在同一事务内写入 `consumed_at_ms`
- **复用**：不允许，第二次 UPDATE 会被触发器拒
- **过期**：过期即废，需重新跑 gate

token 不是通行证，是「这次检查的快照凭证」。5 分钟足够从检查走到写入，又短到不会掩盖中途变化。

### 库不可得 ⇒ 默认不放行（fail-closed）

`release_gate` 打不开库时返回 `ok=false` + blocker `gate_unavailable`，**不签发 token**。

原因不是「保守」，而是**判库 ≠ 写库**：门禁打不开库 A、写入落在库 B（路径配错 /
环境变量指错 / 传了别的 `conn`）时，空库上判「关闭态」会放行一次本该被拦的写入。
真需要放行的场景（库还没建、只想确认门禁不拦的一次性运维脚本）必须**显式**传
`allow_unavailable=True`。

`gate_unavailable` 刻意**不在** blocker 枚举里：它不是一项业务检查，而是门禁根本没跑起来；
进枚举会把「跑不了」伪装成「跑过了」（改变 `checked` 计数与返回顺序）。

### 某项检查判不了 ⇒ 同样不放行（`check_error`）

已开闸项目上，某一项 blocker 求值抛异常（表结构漂移、SQL 报错、半迁移）时，
返回 `ok=false` + blocker `check_error`，**不签发 token**。

旧行为是 `logger.warning` 后**跳过该项** —— 于是这条检查静默通过，Story 可能被放行。
「完成门禁」唯一会静默放行的地方就是这里，必须堵死。

口径边界：

- **关闭态不变**：未开闸项目连求值都不发生 ⇒ 同一注入下仍 `ok=true`（零行为改变）；
- **显式 `checks=` 不变**：`check_story_complete` 那条老硬门照旧**抛异常**（不吞）；
- **人类仍是出口**：`can_override=true`，`override_gate(reason=...)` 可显式承担后果，
  审计里记下当时的 blocker 清单（含 `check_error`）；
- 明细进 `snapshot.errors`（`{check, error_type}`），日志走 `logger.error`；
- `doctor` 的 `F4 门禁策略` 报出「哪些项目开了闸」，并在开闸时提示本纪律 + 一行回滚 SQL。

设计说明见 [design/release-gate.md](../design/release-gate.md)。

---

## 四、触发器兜底

`flow_stories.status` 变为 `done` 或 `archived` 时，`BEFORE UPDATE` 触发器检查是否存在匹配的未消费、未过期 token，不存在即 `RAISE(ABORT)`。

这一层覆盖所有路径：未来新写的代码、手工改库、卡片回调。Python 层拦不住的东西，这里能拦住。

触发器同时消费 token，所以它不只是检查，也是兑现：一次 token 只能推进一次状态。

---

## 五、人类 override

人类归档不再是「不检查」，而是「检查后显式覆盖」：

1. 以人类身份调用 `release_gate`
2. 存在 blockers 时返回 `can_override=true` 与完整清单
3. 人类确认原因后调用 `override_gate`
4. 签发的 token 带 `override_reason`
5. 写审计，并在下游永久标记「人类覆盖归档」

区别在于：**默认路径不给过，人类可以显式承担后果**，而不是人类路径根本不检查。

---

## 六、灰度

不能一步切换：历史数据里「已完成但未验收」的 Story 会立刻无法归档。

1. ~~**装 schema，不启用**~~：两个 schema 都可以直接执行，`gate_policy` 为空 ⇒ 行为不变（已落地）
2. ~~**改调用方**~~：四条归档路径与完成路径改为先问 `release_gate`（影子期只记录、不阻断）（已落地）
3. ~~**代码切阻断**~~：调用方改为「不通过就不写」—— 归档入口抛 `gate_blocked`，
   自动归档不动、工具回 `blocked`、飞书回报 blockers、待收口超时交人工（已落地，批次 4）
4. ~~**收口**~~：`observe`（只记录）已删除，gate 成为唯一判据（已落地）

**现在欠的只剩「置 `enforce=1`」这一步，而且它是数据行、按项目开**：
`INSERT INTO gate_policy(project_id, enforce) VALUES ('<项目>', 1)`；不开闸的项目行为与
改动前完全一致（关闭态 `release_gate` 第一时间放行，不算 blocker、不写表）。

顺序反了会很痛：先置 `enforce=1` 再改调用方，等于在存量数据上直接开闸。

回滚是一行 SQL：`UPDATE gate_policy SET enforce=0`，不需要重启。

---

## 七、Git 服务端钩子契约（先冻结，暂不实现）

主流程稳定后再接入。接口先定死，避免届时改动上游。

```
POST /internal/git-gate
```

请求由代码托管服务端的 pre-receive 钩子构造，仅内网可达：

```json
{
  "gitlab_user": "alice",
  "ref": "refs/heads/task/task-1a2b3c4d/r-run-9f8e7d6c",
  "commits": [{"sha": "...", "parent": "...", "author_name": "...", "author_email": "..."}],
  "protocol": "ssh",
  "repo": "game/client"
}
```

### 判定顺序

1. 绑定表查不到 `gitlab_user` ⇒ `unbound_git_identity`
2. 分支名不匹配 `task/<task_id>/r-<run_id>` ⇒ `wrong_branch`
3. 任务不是 `in_progress` ⇒ `task_closed`
4. 无 active claim ⇒ `no_active_claim`
5. `claim.owner_uid` 为空 ⇒ `agent_without_owner`
6. `claim.owner_uid != human_at(gitlab_user)` ⇒ `git_identity_mismatch`
7. 租约过期 ⇒ `lease_expired`
8. fence 与分支头不一致 ⇒ `stale_fence`
9. 全部通过 ⇒ 放行，写 `pushed_commits`

### 设计要点

- **只信 `GL_USERNAME`**：commit author 可以随意填写，是自述；`GL_USERNAME` 由服务端在 SSH 认证后注入
- **不支持 deploy key**：仓库级凭据没有用户身份，`GL_USERNAME` 为空，会破坏「一人一账号」的关联
- **性能**：单次数据库读，不经过模型与网关，2 秒超时
- **不可达策略**：放行并标记 `unverified_pending`——可以提交，但不能交付、不能合并，恢复后补验。不丢工作，也不放松权威

### 能解决什么，不能解决什么

能解决：撤权后即使对方仍持有 git push 权限，推上来的提交也不被承认。**能 push 不等于能落地。**

不能解决：同一 owner 的多个智能体共用一个 Git 账号，因此在 git 层无法互相隔离。平台保证跨 owner 隔离，不保证同 owner 内多智能体隔离。

---

## 八、验收清单

### 并发与原子性

- 20 轮并发领取同一任务，成功数恒为 1
- 同一幂等键重放 5 次，只产生一次副作用
- 依赖未完成时领取返回 `dependency_unmet`
- fence 单调递增，释放后重新领取继续递增（不回到 1）

### 身份与授权

- 无凭据 / 伪造凭据 ⇒ 401
- 账号停用 ⇒ 401
- 非项目成员 ⇒ 404（不是 403，避免探测）
- 只读角色调写接口 ⇒ 403
- 撤权瞬间，在途 run 的下一次写被拒
- 低角色授予高角色 ⇒ 拒绝
- 授给自己的子 agent ⇒ 拒绝
- AI 提议授予 owner 未获人类批准 ⇒ 不生效

### 租约与接管

- 旧 fence 的写 ⇒ 409，新执行者状态不变
- 租约到期前 1ms / 后 1ms 判定正确
- 客户端时钟快 5 分钟不影响服务端判定
- 断网 60 秒可继续，120 秒后原 fence 全拒
- `stop_confirmed=false` 必须出现在接管报告中

### 交付与验收

- 跨 owner 的两人互验通过
- 同一 owner 的两个智能体互验被拒
- v1 退回、v2 通过后，v1 结论仍可读且不可改
- 新交付顶替后旧 `accepted` 不参与门禁
- 非 git 产物可复核
- 同内容重复提交返回同一 delivery_id

### 门禁

- 未验收 Story 走全部归档路径失败
- 直接改库归档被触发器拒
- 人类 override 成功且审计可查
- token 只能用一次
- 待收口超时不再自动归档

### 钩子（暂缓）

- 无单 / 单已关闭 / 非本人 claim 的 push 被拒
- 未绑定账号 push 被拒
- 用他人 SSH key 推自己的 claim 分支被拒
- deploy key push 无法识别（明确不支持）
- gate 不可达时行为一致且有留痕
