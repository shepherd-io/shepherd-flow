# 通知桥：内核事件 → 牧笛（设计与用法）

> 它是**可选组件**：不装牧笛就没有这个进程，内核行为与之前完全一致。
> 它以**应用身份**发言（`kind=app`，显示名「内核通知」），不是某个人的身份，也不是某个业务智能体。

---

## 一、职责边界

- **只读内核**：读 `domain_events`（append-only）、`flow_tasks`、`issues`、
  `event_subscriptions`（只读订阅策略，不进内核库）
- **只写自己**：状态库 `notify.db`（游标 + 已发事件 + 失败计数 + 显式订阅游标/已发明细），不碰 `flow.db`
- **只发 id**：消息体只有事件类型、`event_id`、`task_id`、`story_id`，正文永远回内核取
- **不管投递**：离线留存、重连补投、ACK 都是牧笛的职责

---

## 二、链路

1. 内核写 `domain_events`
2. 桥按 `id` 游标增量读取（每轮最多 200 条）
3. 按事件确定收件人（内核 uid），再反查 `account_bindings` 得到牧笛 uid
4. 调 `POST /api/v1/messages`（统一收发口）：`type=chat`（绕行类型，不建立会话状态），
   `msg_id` 由事件确定 ⇒ 重试幂等；凭据决定发送方（桥自己的应用凭据）
5. 成功后推进游标 + 记 `sent_events`；失败**不推进**，下一轮重试（保序、不丢）

两种消费模式（D7 · 项目级）：

- **内置默认模式**：项目在 `event_subscriptions` 没有任何行 ⇒ 沿用下面三～五节的
  5 条规则与全局 `last_rowid` 游标（行为与之前完全一致）
- **显式订阅模式**：项目存在任意订阅行（含 `paused` 与 `wake`）⇒ 只为该项目的
  `mode=notify AND state=active` 订阅投递，**不再**跑内置 5 条规则

---

## 三、收件人怎么定（内置 5 条规则）

- `task.dispatched` / `task.reassigned` → 新指派人（真实 payload `to_uid`，
  兼容旧键 `assignee_uid`，退回任务当前 assignee）
- `delivery.submitted` → 故事 owner（提交了要有人验收）；任务 id 由 payload `task_id` 查
  （事件的 `resource_id` 是交付单号，不能当任务 id）
- `acceptance.decided` → 任务 assignee（谁交付谁关心结论）；任务 id 同上由 payload `task_id` 查
- `claim.expired` → 原持有人（真实 payload `expired_uid`，兼容旧键 `holder_uid`）

三条跳过规则：

- 收件人 = 触发者本人 → 不推
- 收件人没有牧笛映射 → 不推（它没接牧笛，推了也没人收）
- 事件不在白名单 → 不推

---

## 三点五、显式事件订阅（4C · D7）

项目在 `event_subscriptions`（`flow.db`，只读）有任意订阅行即进入显式订阅模式；
桥**只写自己的** `notify.db`，不写 `flow.db`。

- **订户与收件人**：收件人取订阅行的 `subscriber_uid`，经 `identity db` 的 Flute 绑定
  解析为牧笛 uid；解析不到 ⇒ 永久跳过（记 `subscription_skipped`）并推进该订阅游标，
  不堵后续事件
- **匹配语义**：事件动作按 `event_types` 的 glob 匹配（`*` / `?`），`filters`（`resource_types`
  与顶层 `payload` 精确匹配）—— 复用 `flow/subscriptions.py` 的 `pattern_matches` /
  `matches_filters`，不在桥里另写一套语义
- **`mode=wake`**：通知桥一律忽略（4D 的宿主侧消费者负责，见
  [gateway.md §8.6](gateway.md)）—— 不建游标、不推进、不发消息；
  但这些行仍让项目进入显式订阅模式
- **独立状态**（`notify.db` 新增表，不改旧表语义）：
  - `subscription_cursors(subscription_id PK, project_id, epoch, cursor_event_id, updated_at_ms)`
  - `subscription_sent(subscription_id, event_id, msg_id, sent_at_ms, PK(subscription_id, event_id))`
  - `subscription_skipped(subscription_id, event_id, reason, at_ms, PK(subscription_id, event_id))`
- **新订阅首次看到**：游标初始化到该订阅 `subscription.created` 事件的 id；找不到事件时
  用 `created_at_ms` 时刻该项目的 max event id —— **绝不从 0 重放历史**
  （与 4D 宿主侧消费共用 `flow/subscription_cursor.py` 的 `init_cursor`）
- **`paused`**：不投递、游标不动；恢复（`active`）后从原游标追平
- **epoch 变化**（reset-cursor）：取最新一条同 epoch 的 `subscription.cursor_reset` 的
  payload `after_event_id` 重置游标并记录新 epoch，不重放 reset 之前的事件
- **删除订阅**：不再投递；历史 `subscription_sent` 保留
- **幂等 `msg_id`**：显式订阅仍用 26 字符 ULID 形态 —— 时间位取事件 `occurred_at_ms`，
  后 80 位 = `sha256(f"{subscription_id}:{event_id}")` 前 10 字节；同一事件同一订阅
  重试得同一 `msg_id`。发送前查 `subscription_sent`，已存在则只推进游标不重复 POST
- **失败隔离**：每个订阅独立游标、独立重试 —— 某个订阅瞬时失败（网络 / 5xx）只停它自己，
  其他订阅照常投递；永久失败（4xx 等）跳过并推进它的游标
- **dry-run**：只预演，不推进游标、不写 `subscription_sent` / `subscription_cursors`

---

## 四、白名单（默认）

`task.dispatched`、`task.reassigned`、`delivery.submitted`、`acceptance.decided`、`claim.expired`

默认关闭（噪声大）：`task.claimed`、`claim.released`、`claim.revoked`、`story.advanced`、`acceptance.created`。

---

## 五、身份与应用

「内核通知」是一个**内置应用**：

- `identities.kind = 'app'`
- `app_profiles`：`owner_uid`（必须是人）、`scopes = events:subscribe,notify:send`、`builtin = 1`
- 牧笛侧账号类型已支持 `app`（注册时带 `kind=app` + `owner_uid`），显示为「内核通知」；
  权限与审计在内核侧，牧笛只负责投递

---

## 六、命令

```bash
# 一次性开通：牧笛建号 → 内核落 app → 写配置（0600）
# --flute-url 可省略：缺省走 SHEPHERD_FLUTE_ENDPOINT → deployment → 默认
python -m shepherd.notify provision \
  --flute-url http://127.0.0.1:8765 \
  --admin-token "$FLUTE_ADMIN_TOKEN" \
  --owner <人类的 内核 uid>

python -m shepherd.notify once --dry-run   # 只看要发什么，不发
python -m shepherd.notify once             # 推一轮
python -m shepherd.notify run --interval 5 # 常驻
python -m shepherd.notify status           # 游标 / 已发 / 失败 + 显式订阅游标列表
```

`status` 输出 JSON 保留原字段（`cursor` / `sent` / `failed` / `permanent` /
`oldest_failure_ms`），并追加 `subscriptions`: 每个显式订阅的
`subscription_id` / `project_id` / `epoch` / `cursor` 列表（无订阅时为空数组）。

配置在 `~/.shepherd/notify.json`（0600），包含牧笛地址与凭据；**agent_key 明文只出现一次**。

---

## 六点五、显示名可改（第三方基座）

框架可作为基座交给第三方，通知显示名随之可改（例如第三方工作台改成「客户通知」）：

- 开通时指定：`--display "客户通知"`
- 或用环境变量：`SHEPHERD_NOTIFY_DISPLAY=客户通知`
- 已开通的改法：改 `~/.shepherd/notify.json` 的 `sender_label`，重启桥即可（不必重新注册牧笛账号）

显示名只影响消息里的 `title` 与牧笛侧这个账号的称呼，**不影响权限与审计**。

## 七、失败分类（保序与不堵队列）

- **瞬时**（网络、超时、`5xx`、`408`、`425`、`429`）：保序重试，游标停在原地，
  下一轮从这条继续；`status` 里的 `failed` 和 `oldest_failure_ms` 用来看积压
- **永久**（其余 `4xx`、报文不合法）：跳过并写 `skipped_permanent`，游标前进 ——
  一条收件人已被停用的通知不能把后面所有通知堵死
- 重试幂等：`msg_id` 由事件确定，牧笛按它去重，崩溃后重发不会重复投递

- 发送失败：记 `failed_events`（尝试次数、最后错误、时间），游标不动，下一轮重试
- 牧笛不可达：同上，桥不退出、不丢事件
- 观测口径：`status` 的 `failed` 与 `oldest_failure_ms`；牧笛侧另有 `pending_oldest_age_s`
- 停止桥：`systemctl --user stop shepherd-notify`，事件不会丢（内核是 append-only）

---

## 七点二、当前未强制的部分（第三方接入前要补）

- `app_profiles.scopes` 目前是**声明式**：落库、可审计，但没有代码校验。
  桥是我们自己的代码，不受影响；第三方应用接进来之前必须让 scope 真正生效
- 安装器的自动开通是**半自动**：需要显式提供 `SHEPHERD_FLUTE_ADMIN_TOKEN`
  （牧笛的 `.admin_token` 在牧笛应用目录里，安装器不猜路径），缺它就只打印命令

## 七点五、安装时自动开通

`install.sh` 装完牧笛（`--with-flute` 或菜单里选了牧笛）会顺手调用
`notify_auto_provision`：拿到 `SHEPHERD_FLUTE_ADMIN_TOKEN` 与 `SHEPHERD_NOTIFY_OWNER`
就自动开通桥；缺任意一个只打印下一步命令，**不影响安装退出码**。

- `SHEPHERD_FLUTE_ADMIN_TOKEN` — 牧笛管理员凭据（只在开通时用一次，不落盘）
- `SHEPHERD_NOTIFY_OWNER` — 应用的人类 owner（内核 uid）
- `SHEPHERD_NOTIFY_DISPLAY` — 显示名（默认「内核通知」）
- `SHEPHERD_FLUTE_ENDPOINT` — 牧笛地址（默认 `http://127.0.0.1:8765`；唯一 resolver，旧名 `SHEPHERD_FLUTE_URL` 仅兼容并已弃用）

## 八、安装与开关

- 装牧笛时默认一起装桥（`--no-notify` 可跳过）
- 没装牧笛 ⇒ 不装桥；装了也可 `disable`，不影响内核任何行为
- 卸载桥**不删**牧笛账号（保留历史与审计），只停进程；账号注销是单独的人工动作
