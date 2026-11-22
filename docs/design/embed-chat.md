# 可嵌入对话窗（第三方工作台接入）设计

> 状态：草案，待实现
> 关联：`unified-uid.md`（身份）、`web-chat-multi-agent.md`（网页聊天本体）
> 依赖：B2（网页聊天以牧笛客户端身份收发）完成后开工

## 1. 场景

外部团队用本框架搭了一个工作台。工作台有自己的账号体系（多用户），希望在自己的页面里**嵌入一个对话窗**：
用户点「和智能体对话」，弹出一个能聊天的窗口，跟指定的智能体说话。

他们只要提供一个入口；身份、消息、会话、离线队列全部由我们这侧解决。

## 2. 结论：iframe + 短时签名令牌

```
工作台后端                              我们这侧
─────────                              ────────
用租户密钥签 token  ────────────────→  /embed?token=…
（10 分钟有效，不暴露给前端）            校验 → 解析身份 → 渲染对话窗
                                        ↓
                                   POST /embed/api/send
                                        ↓
                                   牧笛（以该用户 uid 发送）
```

为什么是 iframe 而不是 JS SDK：

- **隔离**：他们的 CSS / 全局变量 / 前端框架版本不会碰坏聊天窗，反之亦然
- **免 CORS 与三方 cookie**：不需要在他们的域下设 cookie，令牌走请求头
- **升级解耦**：我们改界面不需要他们发版
- **接入成本**：一段 iframe + 一个后端签名函数

## 3. 接入契约（给对接方的最小说明）

### 3.1 令牌

工作台后端用约定密钥签 JWT（HS256）：

```json
{
  "aud": "embed",
  "tenant": "acme",
  "sub": "u_10293",
  "name": "张三",
  "agent": "agent-a",
  "exp": 1795239999
}
```

- `sub` 是他们侧稳定的用户 id —— **必须不变**，换 id 等于换人
- `agent` 是**必填**：一个令牌只对一个智能体（least privilege）。对接方的入口决定「跟谁聊」，我们的窗口不做选择器
  - 需要多个入口 ⇒ 各自签各自令牌，不要用一个令牌在窗口里切人
- `exp` ≤ 10 分钟；过期后由父页通过 postMessage 换新令牌
- 密钥只在他们后端，前端永远拿不到

### 3.2 嵌入

```html
<iframe
  src="https://chat.shepherd-flow.io/embed?token=eyJ..."
  style="width:420px;height:640px;border:0"
  allow="clipboard-write">
</iframe>
```

### 3.3 事件（可选）

父页监听 `message`，我们发：

- `{type:"embed:ready"}` —— 渲染完成
- `{type:"embed:resize", height:640}` —— 建议高度
- `{type:"embed:unread", count:2}` —— 未读数（供他们做红点）
- `{type:"embed:need-token"}` —— 令牌将过期，父页回 `{type:"embed:token", token:"…"}`

## 4. 身份模型：工作台是又一个渠道

先对齐术语：**租户 = 对接我们的一方（那个工作台团队）**，不是他们的每个员工。一个租户一份密钥、一份白名单；租户里的每个用户用 `sub` 区分。

- `channel = "workbench:<tenant>"`，`claim = "user_id"`，`scope = "tenant"`
- 首次进入：按 `(channel, claim, sub)` 查绑定；没有则**铸一个 uid**（`kind=human`），再把这条绑定落下
- 与飞书/网页身份**默认不合并**（按当前决定：他们是独立的人）；将来要合并，走显式绑定，不靠姓名/邮箱猜
- 会话键仍是 uid：同一个人在工作台、在网页、在飞书各自是独立会话，身份归属同一个 uid 时才共享记忆

## 5. 权限与会话边界

| 事项 | 规则 |
| --- | --- |
| 能跟谁聊 | 租户白名单（`agents: ["a","b"]` 或 `"*"`）；越权 ⇒ 403，不提示存在性 |
| 能读什么 | 只读 `(该 uid, 该 agent)` 这一条 1:1 会话，不暴露其他会话 |
| 令牌作用域 | 绑定 `tenant + sub + agent`，换 agent 必须换令牌 |
| 频率 | 每令牌 30 次/分钟；超限 429 |
| 内容 | 单条 ≤ 20 000 字符（与现有上限一致） |

## 6. 服务端落点

- `GET /embed?token=…` —— 返回 iframe 内的 HTML 壳（无 token/令牌非法 ⇒ 403 页，不泄露任何目录）
- `POST /embed/api/session` —— 校验令牌，返回 `{uid, agent:{uid,handle,name,online}, conversation_id, since_seq}`
- `GET /embed/api/messages?conversation_id=&since_seq=` —— 增量拉取
- `POST /embed/api/send` —— `{conversation_id, text, client_msg_id}`；`client_msg_id` 用于幂等
- 所有接口都从 `Authorization: Bearer <token>` 取身份，**不读 query 里的 uid**

响应头：`Content-Security-Policy: frame-ancestors <租户域名>`（按租户配置，不用 `*`）。

## 7. 与通用网页聊天的关系

- 同一套后端（网页聊天 = 牧笛人类客户端），嵌入只是**换了一个入口和一层鉴权**
- 差别只在：网页聊天用登录 cookie，嵌入用租户令牌；界面复用同一个对话组件
- 因此 **实现顺序必须是 B2 先完成**，否则嵌入要重写一遍消息层

## 8. 验收

1. 未带令牌访问 `/embed` ⇒ 403，页面不出现任何智能体信息
2. 令牌过期 ⇒ 403 并触发 `embed:need-token`
3. 两个租户的用户 id 相同（都是 `u_1`）⇒ 各自绑到不同 uid，会话不串
4. 同一 token 重放发消息 ⇒ `client_msg_id` 去重，牧笛只有一条
5. 白名单外的 agent ⇒ 403
6. iframe 内发送后，智能体回复 3 秒内出现在窗口内
7. 工作台页面刷新 ⇒ 历史完整（按 seq 拉取，不依赖本地缓存）

## 9. 风险

- **令牌伪造**：密钥泄露等于可冒充任意用户。缓解：每租户独立密钥、只在他们后端、可轮换、失败计数告警
- **多租户混淆**：所有查询必须带 `tenant`，且 uid 由绑定推导而不是请求参数
- **iframe 被嵌入站点利用**：`frame-ancestors` 白名单，不用 `*`
- **结算与配额**：多租户下消息量会涨，先按租户记计数，后续再谈限流策略

## 10. 决定记录（2026-11-22）

**身份口径：第三方发他们自己的身份，我们做映射。** 不是我们发 uid 让他们存，也不是让他们直接用我们的 uid。

- 对接方签令牌时 `sub` 用**他们系统里稳定不变的用户 id**；我们只在首次见到 `(tenant, sub)` 时铸一个本地 uid，并写一条绑定
- 映射沿用身份账本的三键：`channel = workbench:<tenant>`、`claim = user_id`、`scope = tenant`
- 同一个 `sub` 换名字不影响归属（`name` 只做展示，可变）；同一个 `sub` 换 `agent` 是另一个会话，不是另一个人
- 不做自动合并：他们的人与飞书/网页的人默认是两个人；要合并走显式认领
- 吊销：删绑定即可，uid 保留（历史消息不丢）；再次进入会重新铸一个新 uid —— **换号即换人**，这是有意的

### 实施分期（P0 只做能跑通的最小闭环）

- **P0**：令牌校验（HS256 + aud/exp）→ 绑定/铸 uid → `/embed` 壳页 → session / messages / send 三个接口 → 单测。不含 postMessage 换令牌，不含 unread 事件
- **P1**：`embed:need-token` / `embed:token` 续期、`embed:unread`、父页高度自适应
- **P2**：租户管理（签发 / 轮换 / 吊销密钥，白名单后台可改）
