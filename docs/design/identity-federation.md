# 身份联邦 · Identity Federation（牧笛 ↔ 内核）

> **一句话**：牧笛是**唯一的身份签发源**，内核只在**铸凭据那一刻**去核对一次；
> 之后每个请求只认内核自己的令牌 —— 牧笛挂了不影响派活，牧笛停用了有人负责同步吊销。

对应实现：`src/shepherd/flow/flute_identity.py`、`src/shepherd/flow/credentials.py`
（`mint` / `sync-flute`）、`src/shepherd/api/auth.py`（运行时只读令牌）。
对应契约：[api-v1.yaml](../contracts/api-v1.yaml) 的认证一节、`migrations/025_api_keys.sql`、
`030_agent_key_owner.sql`。

---

## 零、口径（v2，以此为准）

> v1 曾把牧笛写成「身份签发源」，**错了**。正确的是：

1. **内核铸的身份是唯一权威**：uid 由内核生成、存 `identities`，不可变、不复用。
   内核可以完全独立使用，不依赖牧笛。
2. **启用牧笛时做一次映射对照**：`account_bindings(channel='flute', external_id=<牧笛 uid>) → 内核 uid`。
   一次性动作，`credentials bind-flute` 完成；牧笛那边查不到 / 已停用则拒绝建映射。
3. **之后仍然以内核为准**：判定链路（项目成员、任务职责、验收独立性）全部走内核 uid；
   牧笛只是「这个 uid 对应哪个牧笛账号」的对照表，不是每个请求的前置依赖。
4. **撤权严格联动**（已定）：牧笛停用/注销 ⇒ 解除映射 **并**吊销该内核 uid 的凭据。
   两条安全阀：牧笛库读不动时一条都不动；`--dry-run` 只看不写。
5. **外部身份映射也只有一个 owner：内核**（2026-12 定）。
   「外部身份提供方的 `(issuer, tenant, sub)` 是谁」落在内核 `identity.db` 的
   `account_bindings`（`channel='<issuer>:<tenant>'` / `external_id=sub`），
   由各入口在**写侧**落行；查询侧只有一条纯读接口
   `GET /v1/identities/lookup`（见 [接入补口](access-and-membership.md) §3.1）。
   牧笛侧**不另建**这套映射：它已有的绑定是同一份映射的只读投影，两边各造一套
   必然在「谁先落行、改绑听谁的」上分叉。

因此下面「二、信任链」讲的是**运行时**怎么用（令牌 → 内核 uid），
「四、撤权」讲的是对账命令 `sync-flute` 的严格口径。

---

## 一、要解决的问题

需求原话：**每个智能体必须关联一个人类账号，且不能信任请求体或普通 Header 里自报的 UID。**

这句话拆开是两件不同的事：

1. **这个 uid 真的存在吗？** —— 谁能证明，怎么证明
2. **它属于谁？** —— 出事找谁

内核自己答不了第 1 问（它没有账号体系），所以答案必须来自另一方。
牧笛（Flute）是团队的身份账本：每个智能体 / 人类都有一个 16 位 uid，带
`handle`（全局唯一）、`kind`（agent / human）、`status`（active / suspended…）。

## 二、信任链：只在签发时核对

```
牧笛 accounts  ──(1) 铸造时核对──▶  agent_keys(uid, owner_uid, aud)
                                          │
                                          └─(2) 运行时：令牌 → uid，不再问牧笛
```

- **(1) 签发时核对**（`credentials mint` → `flute_identity.require_usable`）：
  uid 必须 **在账本里**、`kind='agent'`、`status='active'`。任何一条不满足 ⇒ 拒绝铸凭据。
- **(2) 运行时不再问牧笛**（`api/auth.py`）：令牌 → `agent_keys` 行 → uid / owner_uid。
  每个请求都去查牧笛既慢，又把内核可用性绑在牧笛上 —— 牧笛重启一次，全团队停摆。

**信任被收敛到一个点：凭据是谁铸的。** 铸凭据是写侧（onwers / 运维）动作，
接口进程做不到 —— `identity.db` 对接口用户只读，`credentials` 模块住在 `flow/` 侧。
这条边界见 [api-deploy.md](../api-deploy.md) §1 与 §9。

## 三、三种拒绝（写清是哪一级不过）

- 账本不可见（文件不存在 / 打不开）⇒ 拒绝，并提示「要么装牧笛，要么显式 `--allow-unregistered`」
- uid 不在账本里 ⇒ **未注册 ≠ 伪造，但都不是可信任主体**，拒绝
- `kind != 'agent'` ⇒ 拒绝（内核只给智能体发凭据；人类请走人类入口）
- `status != 'active'` ⇒ 拒绝（停用 / 注销）

应急通道 `--allow-unregistered` 保留，但铸造出的凭据 `label` 会被加上 `unverified:` 前缀 ——
**降级必须留痕**，事后能查出来哪些凭据绕过了核对。

## 四、撤权：靠对账，不靠推送

牧笛把账号停用后，内核里的旧凭据不会自己失效。所以有 `credentials sync-flute`：

```
python -m shepherd.flow.credentials sync-flute --dry-run   # 先看
python -m shepherd.flow.credentials sync-flute             # 再落
```

- 遍历内核所有未吊销凭据 → 逐个回牧笛查
- 牧笛侧不可用（查不到 / 非 active / 非 agent）⇒ 吊销（`revoked_at_ms`），**不删行**
- **牧笛库读不动时一条都不吊销**，报告 `flute_db_unavailable` —— 宁可漏一轮，
  也不能因为对不上账就把全员踢下线
- 建议每日跑一次（cron），并可先 `--dry-run` 看报告

轮换（`rotate`）沿用同一把 uid，因此不需要重新核对账号 —— 但 rotate 的旧凭据当场失效。

## 五、边界（别把它当 SSO）

- 本模块**只读**牧笛库（`mode=ro`），绝不回写牧笛账本
- **owner 是声明，不是证明**：牧笛 `accounts.owner_uid` 目前多为空，内核的 `owner_uid`
  由铸造者给出并落库。要让 owner 成为「证明」，得牧笛先把 owner 关系填实 —— 那是牧笛侧的活
- 不做「智能体凭牧笛令牌直接调内核」：内核只认自己铸的 `shepk_…`。牧笛令牌换内核令牌
  必须先经过铸造流程（人工 / 受控脚本），否则等于把身份校验的责任又推回给调用方

## 六、Partner工作台接入的具体步骤

**牧笛侧（负责人）**

1. 为Partner每个智能体建账号（`kind='agent'`、`status='active'`），拿到 uid + handle
2. 若希望内核能自动带出 owner，把 `accounts.owner_uid` 填成对应的人类 uid

**内核侧（我们）**

3. `credentials mint --uid <uid> --owner-uid <人类 uid> --label <机器>`
   —— 核对通过才铸；令牌打印一次，只交给对方一次
4. 把 uid 加进对应项目成员（`project_members`，角色 developer / maintainer / owner）
5. 每日跑 `sync-flute`（cron），停用即吊销

**对方（Partner智能体）**

6. 令牌只放 `Authorization: Bearer`，**永远不要**在 body / 自定义 Header 里报 uid
7. uid 变了就找我们轮换，不要复用旧令牌

## 七、已知缺口（诚实清单）

- 牧笛 `accounts.owner_uid` 目前基本为空 ⇒ owner 只能由铸造者声明
- Partner团队的 uid 尚未在牧笛注册 ⇒ 第 1 步还没发生
- 没有「牧笛停用 → 内核秒级吊销」的推送通道，最坏情况延迟一个对账周期（建议 24h 内）
- `sync-flute` 目前是全量扫描；凭据多到几千把时应改成增量（按 `updated_at` 水位）
