# 网页聊天多智能体入口（牧笛 IM 形态）设计

> 状态：草案，待实现
> 前置：`unified-uid.md`（身份层）、`chat.shepherd-flow.io` 已切为登录态入口（第 A 步）
> 目标读者：实现者

## 1. 一句话

`chat.shepherd-flow.io` 登录后是一个**企业 IM 形态**的界面：左边是智能体联系人列表，右边是该智能体的会话。网页本身不是「又一个网关客户端」，而是**牧笛的一个人类客户端**——人以 uid 上总线，智能体照旧从各自的网关接入。

## 2. 现状核查（实现前必读）

已经有的：

- **UI 骨架**：`server.py` 的 `DEFAULT_TABS`（牧羊人）+ `_flute_tabs()`（牧笛通道）共同构成左侧列表，已经是「多页签」形态，不是单窗口。
- **牧笛能力**：`accounts`（human/agent 同构）、`credentials`（`device_key` 给人类）、`conversations`（1:1，参与者排序后唯一）、`flute_messages`（会话内单调 `seq`）、WS 多设备桶按 `uid`。
- **智能体侧**：`run_feishu._on_flute_message` 已经把牧笛入站桥成飞书形态进管线，智能体不需要为网页入口改任何代码。
- **身份**：`mumuian` → uid `K8PMERMPYZXYYW9S`，`feishu/union_id`、`feishu/open_id`、`web/username` 三条绑定齐备。

还缺的（本设计的全部工作量）：

1. **人类账号**：牧笛 `accounts` 里没有 `kind='human'` 的行；`mumuian` 的 `web_users.flute_agent` 是空的。
2. **人类凭据**：没有 `device_key`，所以 `_flute_send` 直接 503（它要求 `flute_agent` + token）。
3. **联系人来源**：现在的 tab 来自 `channels`（频道/群），不是「智能体」。IM 形态要列**活着的 agent 账号**。
4. **会话模型**：现在读的是 `channels/{id}/messages`（频道语义），1:1 会话要走 `conversations` + `seq` 增量。
5. **按用户取 token**：`load_flute_token(secrets_dir, username)` 的目录与签发流程还没有落地物。

## 3. 目标形态

```
┌──────────────┬───────────────────────────────┐
│ 联系人        │  与「智能体 A」的会话              │
│ ● 智能体 0    │  ─────────────────────────    │
│ ● 智能体 A    │  你 10:21                     │
│ ● 智能体 B    │  ……                           │
│ ○ 智能体 C(离线) │  智能体 A 10:22                   │
│ ● 智能体 D    │  ……                           │
└──────────────┴───────────────────────────────┘
```

- 联系人 = 牧笛里 `kind='agent'` 且 `status='active'` 的账号，按 handle 排序；在线状态取 `flute_connections`
- 点开 = `GET /api/v1/conversations/{uid}`（没有就建），拿到 `conversation_id`
- 发送 = `POST /api/v1/messages {to: <agent uid/handle>, msg_type: "chat"}`
- 接收 = 同一会话按 `seq` 增量拉（`?since_seq=`），页面可见时每 3 秒轮询一次；后续可换 WS

## 4. 身份与凭据（关键约束）

- **只有一个人能登录**：`mumuian`。登录后把 `web_users.uid` 当身份，**不再用用户名当键**。
- **凭据按用户取**：`web-secrets/<username>.json`（0600），内容是牧笛 `device_key`。**禁止**回落到全局 `FLUTE_TOKEN` —— 那会让网页消息署名为管理员。
- **只读路径同样按用户取凭据**（#86）：`_flute_json` 走 `im.flute_call` 带登录者的 `device_key`，`_display_map` / `_flute_tabs` / `_last_flute_message` 与 `/api/flute/channels|messages` 全部传 token；免登录（`WEB_AUTH=none`）没有登录者，只带空凭据，**仅支持本机回环 Flute**，非回环收到 401 明示「无登录凭据，仅回环可用」。
- **人类账号是投影**：牧笛 `accounts.uid` 必须等于内核 uid `K8PMERMPYZXYYW9S`，`kind='human'`，`handle='mumuian'`。
- **多设备**：网页算一台设备，`device_id = "web-" + <登录会话 id 前 8 位>`，游标落 `device_cursors`，换浏览器就是新设备，历史不丢（按会话 `seq` 拉，不依赖游标）。

## 5. 数据流

```
浏览器登录（mumuian）
  → 校验通过 ⇒ web_users.uid = K8PM…
  → 读 web-secrets/mumuian.json 的 device_key
  → 联系人：GET /api/v1/agents（新增只读接口）或 /api/v1/accounts?kind=agent
  → 选联系人：GET /api/v1/conversations/{agent_uid}
  → 发消息：POST /api/v1/messages（凭据 = device_key）
       ↓ 牧笛投递到该 agent 的 WS（按 uid 分桶，离线则入队）
     智能体网关 _on_flute_message → 正常管线 → 回复走 outbound_identity
       ↓ 回复作为 flute message 落同一 conversation，seq+1
  → 网页按 since_seq 增量拉，渲染气泡；发送成功即本地插入（乐观更新 + msg_id 去重）
```

## 6. 三步实施

**B1（牧笛侧，先做）**
- 新增：`POST /api/v1/accounts` 支持 `kind='human'`（已有 `_register_account`，确认 kind 入参）
- 新增：签发 `device_key`（供人类使用），返回一次明文、只存哈希
- 新增：`GET /api/v1/agents`（只读，列活 agent：uid/handle/display_name/online）
- 验收：给 `K8PM…` 建 human 账号并签发 device_key；用该 key 能 `POST /api/v1/messages` 且 `sender_uid` = `K8PM…`

**B2（内核 Web 侧）**
- `web_users.flute_agent` 写 uid；`web-secrets/<username>.json` 落 device_key
- 联系人列表改为 `GET /api/v1/agents`；会话改为 conversations + seq 增量
- 去掉全局 token 回落（无凭据就 503，并提示「该账号未绑定牧笛身份」）
- 验收：登录后能看到全部 agent 联系人；给某个智能体发消息，它回复出现在同一会话

**B3（收口）**
- 未读计数（`last_read_seq`）、在线状态、发送失败重试
- 端到端验收：三个智能体各聊一句，会话不串、刷新不丢、离线消息补达

## 7. 验收清单

1. 未登录访问 `chat.shepherd-flow.io` ⇒ 302 到登录页；登录后仍是 `mumuian` 一个账号可用
2. 联系人列表与牧笛 `accounts`（agent）一致，离线状态标记正确
3. 网页发出的消息，`flute_messages.sender_uid` 必须是 uid，不是用户名、不是 admin
4. 智能体回复能在 3 秒内出现在对应会话，且不会串到别的联系人
5. 同一账号在手机和电脑打开，看到同一段历史；`device_cursors` 有两行不同 device_id
6. 牧笛重启后，网页刷新历史完整、未读不丢

## 8. 风险

- **凭据泄露面变大**：网页进程持有可直接发消息的 device_key。缓解：文件 0600、按用户隔离、可吊销、不写日志。
- **轮询压力**：3 秒轮询 × 单用户可接受；多用户前要换 WS。
- **人类账号双份真相**：内核 `identities` 与牧笛 `accounts` 必须同 uid。迁移脚本要能在不一致时告警，而不是静默建新号。
- **群聊不做**：`oc_` 与多智能体同屏不在本设计内。

## 9. 登录与会话寿命

**判据：人在用就不该被踢；只有真的闲置才要求重登。**

- **服务端**：`web_sessions.expires_at = last_seen + 7 天`，每次请求滑动续期（`SESSION_TTL`）；
- **浏览器 cookie**：`Max-Age = 30 天`，且每次打开页面（HTML，不是静态资源）重新下发 —— 
  cookie 只是「别让浏览器先扔掉」，判过期的是会话表；
- **单一入口**：`chat.shepherd-flow.io/app/`。`shepherd-flow.io/app/` **301** 过来 —— 
  两个域名是两套 cookie，换域名就得重登；
- **不绑 IP**：手机切网（Wi-Fi ↔ 5G）不该掉登录。

> 为什么改：旧实现 cookie 的 `Max-Age` 也是 12 小时且在登录那一刻定死，
> 服务端虽然滑动续期，浏览器到点照样把票扔掉 —— 表现就是「一直在用，突然要重登」。

## 10. 飞书镜像：默认关闭

牧笛自己已经是 IM —— 人 ↔ 智能体的对话在客户端里就看得见，再把每条消息抄一份
到宿主的飞书 home channel 只是噪音；给第三方工作台嵌对话窗时，那更是**把别人的
对话抄进宿主飞书**。

- 默认 `FLUTE_BRIDGE_MODE=off`：`task` / `request` / `chat` / `answer` / `deliver` 等
  对话类型一律不镜像
- `neg_alert`（协议告警）不受影响：它不是对话内容，`off` 下仍照常送达
- 想恢复旧行为：显式 `FLUTE_BRIDGE_MODE=verbose|compact|result-only`
- 值写错不会悄悄变回全量镜像 —— 朝安静的一侧回落（`off`）

**代码先保留不删**：先关，确认长期无需再彻底删除。
