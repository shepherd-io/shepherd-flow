# 会话读取接口 · Conversations API

> 项目：Shepherd · 关联：Flute · 类型：契约 · 状态：已落地

## 定位

**牧笛是消息工具，不保存聊天记录。**

人和牧羊人的每一句话，都落在牧羊人实例的 `runtime.db`（`sessions` + `messages`）。
牧笛、桌面壳、任何展示层需要「看历史」时，调这个接口拿，**不要自己存一份**。

这样做的三个后果，都是想要的：

1. 只有一份真相 —— 不存在「牧笛里的记录和牧羊人对不上」
2. 不存在复制延迟 —— 消息一落库，所有展示端立刻看得到
3. 换通道不需要迁移数据 —— 飞书说的、网页说的，本来就在同一张表里

## 鉴权与可见性

单用户拓扑（2026-10-25 裁定）：**人 = 完全管理员；智能体 = 只看自己参与的。**

三种凭证：

1. `Authorization: Bearer $WEB_API_TOKEN` —— 人类管理员，**看得到全部会话**
2. `Authorization: Bearer $WEB_AGENT_TOKEN` —— **本实例的智能体**（`SHEPHERD_AGENT_ID`，
   默认 `shepherd:<profile>`），只看得到本实例自己的会话
3. 浏览器已登录（`sh_session` cookie）—— 等同于人类管理员

响应里带 `scope`（`admin` / `agent`）和 `as`（是谁在读），
展示层据此决定要不要显示「其他实例」的分组。

### 为什么不是「牧笛持有一个管理员 token」

那会让牧笛变成 **confused deputy**：任何接上牧笛的智能体都能借它的管理员身份读全部对话。
所以凭证明细到「谁在读」：牧笛要为某个智能体取数据，就得拿**那个智能体在该实例上的凭证**；
没有凭证的智能体，接口直接 401。

未来的会话级授权（某个智能体被允许读某一段）在此基础上加 ACL，不推翻这一层。

**两个 token 都没配时接口直接 503，不开放。**
不能用「回环地址」当鉴权：nginx 反代之后所有请求的 remote 都是 `127.0.0.1`，
那样等于公网可读。

## 端点

### 列会话

```
GET /api/v1/conversations?limit=20&identity=<user_id>
```

- `limit`：1–100，默认 20
- `identity`：可选，只看这个人的会话（飞书 open_id / 网页用户名 / 绑定的身份 id）
- 按 `updated_at` 倒序

响应：

```json
{
  "ok": true,
  "conversations": [
    {
      "id": "6a87f185-1bb3-4566-bd5c-2d41d9823e6b",
      "identity": "ou_example_user",
      "profile": "muyangren",
      "message_count": 8,
      "created_at": "2026-10-25 03:37:05",
      "updated_at": "2026-10-25 03:50:35",
      "platforms": ["feishu", "web"],
      "last": {
        "role": "assistant",
        "text": "✅ 知道网页通道存在…",
        "at": "2026-10-25 03:47:31",
        "origin": "feishu"
      }
    }
  ]
}
```

`platforms` 是这段会话里出现过的通道集合 —— **一段会话可以横跨多个平台**，
因为同一个人在不同通道说的是同一段对话（见「身份绑定」）。

### 取消息

```
GET /api/v1/conversations/<id>/messages?limit=200&before_id=<msg_id>&include_meta=1
```

- `limit`：1–1000，默认 200
- `before_id`：向前翻页（取 id 小于它的消息）
- `include_meta=1`：把网关注入的上下文块也返回（默认过滤掉）

响应：

```json
{
  "ok": true,
  "conversation": { "id": "...", "identity": "...", "profile": "muyangren" },
  "messages": [
    { "id": 101, "role": "user", "text": "那你知道我是谁吗？", "at": "2026-10-25 01:42:04", "origin": "web" },
    { "id": 102, "role": "assistant", "text": "✅ 账号层面我知道…", "at": "2026-10-25 01:42:04", "origin": "web" }
  ]
}
```

## 字段语义

- `origin` —— 这条消息从哪个通道进来：`feishu` / `web` / `flute` / `cli`，空串表示早期数据没记
- `role` —— `user` / `assistant`（`tool` 不返回给展示层）
- `at` —— 服务器本地时间，`YYYY-MM-DD HH:MM:SS`
- 被过滤掉的「系统上下文」「框架注入」块不是人说的话，展示层**不该当气泡渲染**

## 身份绑定（为什么一段会话会有多个 origin）

内核里有一张 `session_bindings`：**一个身份 = 一段会话**，与 30 分钟 TTL、进程边界无关。

网页账户可以绑到别的通道的身份上（如飞书 open_id）：

```bash
python -m shepherd.plugins.platforms.web.accounts set-identity \
    --username mumuian --identity ou_xxx
```

绑了之后，网页消息以那个身份的 `user_id` 落库 ⇒ 飞书和网页写进同一个会话，
`messages.origin` 区分谁在哪个平台说的。

## 部署

```ini
Environment=WEB_API_TOKEN=<32 字节随机串>        # 人（管理员）
Environment=WEB_AGENT_TOKEN=<32 字节随机串>      # 本实例的智能体
Environment=SHEPHERD_AGENT_ID=shepherd:muyangren  # 不写则按 profile 推导
```

生成：`python -c "import secrets; print(secrets.token_urlsafe(32))"`

## 还没做的

- 写接口：目前只读。从牧笛回消息要另开（涉及「以谁的身份说话」）
- 多实例：一个牧笛连多个牧羊人实例时，需要实例注册表（url + token）
- 增量拉取：目前用 `before_id` 翻页，没有 `since` 游标
