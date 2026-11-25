# 接管安全 · Takeover Safety

> **一句话**：租约过期只说明「这张租约不再权威」，**不说明**旧执行者已经停了。
> 接管的正确姿势是「先拿到它已停的证据，再换人」，而不是「过期了就当它死了」。

面向读者：实现 `flow/commands.py` 的人、调 `POST /v1/tasks/{taskId}/reassign` 的
客户端作者、以及在事故里要判断「两个人是不是同时在改同一份代码」的运维。

对应实现：

- `src/shepherd/flow/commands.py` — `reassign`（接管前置检查）、`takeover_silence_ms`、
  `_live_run_of_task`、`_last_run_workspace_id`、`start_run`（写 `workspace_id`）
- `src/shepherd/api/app.py` — `POST /v1/tasks/{taskId}/reassign` 的响应投影、
  `POST /v1/claims/{claimId}/runs` 的入参
- `src/shepherd/flow/db.py` — `runs.workspace_id`（`ensure_schema` 自愈）
- `src/shepherd/migrations/032_run_workspace_id.sql` — 同一列的迁移基线

对应契约：[contracts/api-v1.yaml](../contracts/api-v1.yaml) 的
`/v1/tasks/{taskId}/reassign`、`/v1/claims/{claimId}/runs`、`components.schemas.Run`、
`components.schemas.Error.code`（新增 `takeover_unconfirmed`）。

---

## 一、什么是「接管」

**接管（takeover）= 把一个租约已过期、但原执行者可能仍在运行的任务，改派给新人。**

它和另外两件事必须分开，否则判据会互相顶：

| 动作 | 触发条件 | 服务端做了什么 |
|---|---|---|
| `claim`（首次领取） | 任务无 active 领取 | 铸新 fence、写租约 |
| `release`（放手） | 持租约者自己放手 | 租约落 `released`，任务回可领取 |
| **`reassign`（接管 / 换人）** | 租约**已过期**（或从未有过） | 换 `assignee`、fence 继续单调、交出继承基点 |

关键差别：`claim` / `release` 都有**当事人配合**；接管没有 —— 旧执行者可能已经死了，
也可能还在跑，服务端无法区分。这就是本机制要处理的唯一问题。

---

## 二、三条规则

### 规则① 接管前必须确认旧执行者已停

「确认」只有两条合法路径，服务端不发明第三条：

1. **旧 run 已经 `stop-confirm`** —— 执行者自己回报「我停了」
   （`POST /v1/runs/{runId}/stop-confirm`，落 `state='stopped'` +
   `stop_confirmed_at_ms`）。这是唯一**强证据**。
2. **心跳静默 ≥ 静默窗口** —— 旧 run 还没进终止态，但最近一次心跳距 `now`
   已经超过 `TAKEOVER_SILENCE_MS`（默认 300000ms = 5 分钟，env
   `SHEPHERD_TAKEOVER_SILENCE_MS` 覆盖）。这是**弱证据**：只说明「它至少这么久没
   说话了」，不说明进程真的死了（跨机网络、宿主挂起、日志阻塞都能造出这种静默）。

两条都不满足 ⇒ `409 takeover_unconfirmed`，`details` 带：

```json
{
  "run_id": "run-9f8e7d6c",
  "silent_for_ms": 42000,
  "silence_window_ms": 300000,
  "hint": "先 stop-confirm 或等静默窗口"
}
```

客户端可以据此做正确的下一步：**它不需要猜**是该 stop-confirm 还是等，也不用
去解析 `message`。

> **为什么不用 `already_claimed` 表达这件事**：`already_claimed` 的语义是「任务仍有
> 未过期的 active 租约，先 release」—— 客户端的一步动作是 `DELETE /v1/claims/{id}`。
> 接管前置检查的动作是 `stop-confirm` 或等待。两个码、两个动作，合并会教错客户端。

### 规则② 一人一 worktree，服务端不共享工作区

- 每次执行（run）**自报**自己的工作区标识 `workspace_id`（worktree 路径 / 目录名，
  由执行侧生成），落在 `runs.workspace_id`。
- 接管时响应带 `previous_workspace_id`，让新执行者知道「上一个人可能还占着这个
  目录」—— 要复用就自己确认没有活的旧进程，要干净就新建一个。
- 🔴 **平台不分配工作区**：不建目录、不清理目录、不去磁盘上看它存不存在。理由见
  下节边界 —— 一旦平台「管理」工作区，就等于承诺了它做不到的事。

> 为什么不让服务端直接发一个「安全目录」：执行者可能在另一台机器、另一个运行时
> （本仓 / 容器 / 远端沙箱）。服务端能给出的坐标只有「上一次那台机器用了什么名字」，
> 任何更强的承诺都是假的。

### 规则③ 迟到写入一律 fence 拒绝（已有能力）

新执行者领取后 fence 单调递增（`MAX(fence)+1`）。旧执行者手里的旧 fence
**所有写操作**都是 `409 stale_fence`：心跳、阻塞、停止请求、停止确认、交付全部拒。
这条规则在 [api-and-state-integrity.md](api-and-state-integrity.md) §7.3/§7.4 已有，
本文件不重复实现，只把它列为接管的**最后一道**保障 —— 前两条是「尽量别撞」，
这条是「撞了也不会污染权威状态」。

---

## 三、服务端的能力边界（必读）

**内核只能证明「没心跳了」，不能证明「进程死了」。**

| 想做的事 | 能不能做 | 说明 |
|---|---|---|
| 让旧 fence 的写失败 | ✅ | 唯一保证（规则③） |
| 知道旧 run 最后说话是什么时候 | ✅ | `runs.heartbeat_at_ms` |
| 知道旧执行者报过的工作区名字 | ✅ | `runs.workspace_id`（自报） |
| 停止远端进程 | ❌ | 跨机、跨运行时，平台无此权限 |
| 回收 / 删除远端工作区 | ❌ | 同上；也可能是别人的机器 |
| 阻止旧进程调外部接口 | ❌ | 平台不在调用路径上 |
| 判断「旧进程一定没在改文件」 | ❌ | 做不到，所以才有静默窗口而不是断言 |

因此产品语义只有一句：

> 平台保证**权威状态**不被旧执行者污染，不保证旧执行者没有产生副作用。

下游（看板、日报、验收报告）展示接管事件时，必须带上「凭什么认为它停了」：
`stop_confirmed`（强证据）还是 `takeover_silent_for_ms`（弱证据）。弱证据下的接管
应当被显著标记 —— 它是一次**有风险的重试**，不是一次干净交接。

---

## 四、时间窗口：可配、可测

| 参数 | 默认 | 覆盖方式 | 语义 |
|---|---|---|---|
| `TAKEOVER_SILENCE_MS_DEFAULT` | `300000`（5 分钟） | 代码常量 | 静默多久才敢接管 |
| 实际生效值 | 同上 | env `SHEPHERD_TAKEOVER_SILENCE_MS` | 非法值 / 负数 ⇒ 退回默认 |

- **0 是合法值**：等于「心跳不在当前这一刻就算停」。测试与紧急运维用；生产不该设
  0（那等于取消规则①的弱证据分支，只剩 stop-confirm 一条）。
- 为什么默认 5 分钟而不是心跳级的 60 秒：接管是**换人**，代价远高于「这一次心跳丢了
  先等等」。心跳级误判只是多等一轮，接管级误判是两个人同时改同一份代码。
- 判定用**服务端 `now_ms`**（设计 §7.1）：客户端时钟、执行体是否连着都不参与。
  测试从命令层注入 `now_ms` 即可精确构造窗口两侧，无需真的等 5 分钟。

---

## 五、数据模型

```
runs
  run_id            PK
  task_id           所属任务
  claim_id          这次执行对应的领取（租约的唯一落点在 task_claims）
  fence             执行时拿到的 fence（迟到写入靠它被拒）
  state             running | blocked | cancel_requested | stopped | orphaned | expired
  heartbeat_at_ms   最近一次心跳（服务端写）—— 规则①的弱证据来源
  stop_confirmed_at_ms  执行者回报「我停了」的时刻 —— 规则①的强证据来源
  workspace_id      执行侧自报的工作区标识（迁移 032；空串 = 没申报）
```

- 终止态 = `stopped` / `orphaned` / `expired` —— 进入之后既不算「可能还活着」，
  也不接受任何 run 写。
- 「最近一条可能还活着的 run」判据：`state NOT IN (终止态)`，按
  `heartbeat_at_ms DESC, started_at_ms DESC` 取第一条。一个任务可能有多条历史 run，
  真正可能还在动同一份目录的是**心跳最新**的那条。
- `previous_workspace_id` 取的是**最近开始**的一条 run（不是心跳最新的那条）：它回答
  「上一个人在哪干活」，不是「谁可能还活着」。判据不同就不共用查询。
- 存量行不回填：迁移 032 之前的 run 没有「当时在哪干活」这个事实，空串是如实取值。

---

## 六、判定顺序（`reassign` 内）

```
404 task_not_found
  → 401 凭据 / 账号
  → 403 not_task_responsible（无 task:reassign 角色）
  → 400 to_uid_required / 目标账号不在账上
  → 幂等登记（同键重放拿回上次 200）
  → 过期租约先落 expired
  → 409 already_claimed        ← 仍有**未过期**的 active 租约（动作：先 release）
  → 409 takeover_unconfirmed   ← 旧 run 未终止且心跳在窗口内（动作：stop-confirm 或等）
  → 200（事件 task.reassigned，payload 含 takeover_silent_for_ms / previous_workspace_id）
```

顺序即判据：

- `already_claimed` 在 `takeover_unconfirmed` **之前** —— 未过期的租约本来就不该接管，
  先报「你还得 release」比先报「旧进程还没停」更准确。
- 幂等登记在两者之前：同键重放必须拿回上一次的结果（200 就是 200），不能因为这一
  刻心跳变新鲜了翻成 409。

---

## 七、怎么验证

定向测试（不起网关、不跑全量）：

```bash
pytest -q tests/test_takeover_guard.py
```

用例与规则的对应：

| 用例 | 断言 | 规则 |
|---|---|---|
| 租约过期 + 心跳新鲜 ⇒ 改派 | `409 takeover_unconfirmed`，`details` 三件齐；`assignee` / `revision` 未变；`task.reassigned` 事件数为 0 | ① |
| 心跳静默超窗 ⇒ 改派 | `200`，事件 payload 的 `takeover_silent_for_ms ≥ 窗口` | ① |
| 先 `stop-confirm` 再改派 | `200`（`state='stopped'` 进了终止态 ⇒ 不拦） | ① |
| 未过期 claim ⇒ 改派 | 仍是 `409 already_claimed`（原行为不变） | 顺序 |
| 没有 run / run 已结束 ⇒ 改派 | `200`（没有可担心的执行者） | ① 的边界 |
| `workspace_id` 上报后再读 | `Run` 响应与库里都能读回同一值 | ② |
| 改派响应 | 带 `previous_workspace_id` = 上一条 run 的值 | ② |
| 窗口 env 覆盖 | `SHEPHERD_TAKEOVER_SILENCE_MS` 生效；非法值退回默认 | 四 |

关闭态 / 普通路径的行为不变：没有 run 或 run 已结束 ⇒ 一道都不拦 —— 这是「加检查
不改变既有语义」的硬判据。

---

## 八、被否决的备选

- **过期即接管（本文件之前的行为）** —— 否决原因就是需求原话：「契约过期不代表
  进程或代码工作区已停止」。旧进程继续写同一份代码目录时，fence 只保护权威状态，
  保护不了工作区，冲突会以「莫名其妙的冲突文件 / 半截提交」出现在下一个人手里。
- **服务端直接杀进程 / 删工作区** —— 否决：见第三节，能力上就不成立，写进代码就是
  假承诺。
- **只靠 `stop-confirm`，不给静默窗口** —— 否决：执行者崩溃时永远不会回报，
  任务会被永久卡死（这正是接管要解决的场景）。弱证据必须存在，但要**可配置、
  可观测、下游标记**。
- **把「旧 run 还活着」并进 `already_claimed`** —— 否决：客户端的下一步动作不同
  （release vs stop-confirm/等待），错误码合并会教错客户端。
