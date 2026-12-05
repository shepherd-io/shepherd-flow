# 话题历史消息客户端 · Feishu thread history client

一句话定位：按**话题（thread）**容器分页拉取飞书历史消息，错误**分类**、失败**可重试**。

> 面向读者：改网关消息读取能力 / 做话题上下文回填的人。
> 前置阅读：[网关](gateway.md)（消息如何进出框架）、[适配器契约](../contracts/adapter-contract.md)。

## 一、要解决的问题

群聊历史走 `container_id_type=chat` 时，**普通对话群里的一个话题只返回根消息**，
话题里的回复拿不到。要让智能体看见「这个话题之前聊了什么」，必须换容器：
`container_id_type=thread` + `container_id=omt_…`。

这件事的坑不在「会不会调接口」，而在三处容易各自漂移的口径：

1. **容器口径** —— 用 `chat` 还是 `thread`、话题 id 从哪来（消息体的原生
   `thread_id`，**不是** `root_id`：普通引用回复也带 `root_id`）；
2. **错误口径** —— 权限不足 / 限流 / 话题无效 / 网络失败，调用方要能按类型分派，
   而不是拿到一个字符串去 `in` 匹配；
3. **重试口径** —— 限流与超时值得退避重试，权限不足重试一万次也还是不足。

本模块把这三件事收敛成一份实现 + 一份测试。

## 二、接口契约（`src/shepherd/gateway/feishu_thread.py`）

```python
FeishuThreadClient(app_id="", app_secret="", base_url="", timeout=10.0,
                   max_retries=2, retry_base_delay=0.5).list_thread_messages(
    thread_id, page_size=50, sort="ByCreateTimeDesc", page_token=None
) -> ThreadMessagePage
```

- **凭据**：`app_id` / `app_secret` 为空时走框架统一出口
  `shepherd.feishu_credentials.resolve_feishu_credentials()`（环境变量 → per-profile
  JSON → 全局 JSON），不在这里另抄一套。
- **域名**：`base_url` 为空时用 `shepherd.feishu.resolve_feishu_base()`（支持 Lark 国际版）。
- **一页一次调用**：`page_token` 是入参，`has_more` / `next_page_token` 是出参。
  全量 / 增量策略（「命中上一条消息即停」「最多几页」）属于调用方，客户端不替它拉满。
- **`page_size` 夹到 1..50**；`sort` 只接受 `ByCreateTimeAsc` / `ByCreateTimeDesc`
  （非法值抛 `ValueError`：这是编程错误，不是接口错误）。
- **🔴 不做时间过滤**：`thread` 容器**不支持** `start_time` / `end_time`
  （官方文档明示）。函数签名里根本没有这两个参数 —— 传不进去，也就不会有人误以为
  「过滤没命中」。
- **翻页期间排序不变**：飞书不支持带 `page_token` 时中途换 `sort_type`，调用方必须
  沿用首页的 `sort`。

### 返回的 `ThreadMessagePage`

- `messages`：只读归一化视图，每条至少含
  `message_id` / `root_id` / `thread_id` / `sender` / `create_time` / `body` / `deleted`；
  另带 `parent_id` / `msg_type` / `text` / `updated` / `update_time` / `chat_id`。
- `sender` = `{id, id_type, sender_type, name}`：**姓名优先用接口返回值**（飞书通常
  不回，为空串），下游退到群成员缓存。
- `body` = `{"content": <原始 content JSON 字符串>}`；`text` 是按 `msg_type` 提取好的
  纯文本（`text` / `post` / `interactive` 都走适配器同一套提取口径）。
- `create_time` / `update_time` **归一到秒**（飞书给毫秒，字符串）。
- `has_more` / `next_page_token`；`next_page_token` 只在 `has_more=true` 时非空。
- 支持 `len()` / 迭代 / 下标，调用方可当列表用；`as_list()` 给裸列表副本。

## 三、错误分类

调用方只需 `except FeishuThreadError as exc`，再按 `exc.kind` 分派。
**不会漏出未分类异常**（裸 `RuntimeError` / `httpx` 异常不会逃出本模块）。

| `kind` | 异常类 | 可重试 | 典型原因 |
|---|---|---|---|
| `permission` | `ThreadPermissionError` | 否 | 缺 scope；机器人不在群内 |
| `rate_limited` | `ThreadRateLimitedError` | 是 | `99991400`、HTTP 429 |
| `invalid_thread` | `ThreadInvalidThreadError` | 否 | 话题不可见 / 已删除 / 群类型不支持 |
| `network` | `ThreadNetworkError` | 是 | 超时、连接失败、响应不是 JSON |
| `api_error` | `ThreadApiError` | 否 | 其它非 0 业务码、取 token 失败、凭据缺失 |

- 错误对象带 `code` / `msg` / `thread_id` / `attempts`（**不含凭据**）。
- **`230027` 的文案单列一条**：私聊 `im:message:readonly` 够用，**群聊另需
  `im:message.group_msg`**。注意：`im:message.group_msg` 属敏感权限，需应用管理员
  审批；未获批时群历史调用必然返回 `230027`（私聊同 token 正常）。因此本模块上线
  不代表「群历史已可用」——**能力可用性以实际权限获批为准**。
- 权限集合与 `gateway/feishu_adapter.py` 的 `_PERMISSION_HINT_CODES` 是**同一份**
  （`feishu_thread` 直接引用它），不各写一套。

## 四、重试与超时

- 只重试 `retryable` 类（限流、网络）；默认**最多 2 次**重试 = 最多 3 次尝试。
- 指数退避：`retry_base_delay, 2*retry_base_delay`（默认 0.5s / 1.0s）。
- 单次请求超时 `timeout`（默认 10s，`httpx.Timeout`）；超时归网络类。
- `sleep` 可注入，测试据此**零等待**校验退避次序与次数。

## 五、验证方式

```bash
pytest tests/test_feishu_thread_client.py -q
```

覆盖：单页请求形态与返回字段、翻页 token 透传与排序一致、空话题、权限（含 `230027`
文案与不重试）、限流重试与退避次序、重试耗尽、超时 / 连接失败 / 非 JSON、无效话题、
未归类业务码、取 token 与凭据失败、`page_size` 夹取与非法 `sort`、以及
`feishu_adapter.list_messages` 对 `230027` 的提示回归。

⚠️ **全部基于 fixture / mock，不触碰真实飞书接口**。真实群历史调用以
`im:message.group_msg` 获批为前提，本仓库的测试**不能**证明该权限已获批。
