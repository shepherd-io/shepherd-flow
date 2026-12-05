# 话题增量同步引擎 · Topic incremental sync

一句话定位：在消息进入 lane 之前，把**话题里尚未落库的消息**按游标增量补进会话，
带发言人，供上下文组装使用。

> 面向读者：改群话题上下文 / 排「被 @ 时看不到前情」的人。
> 前置阅读：[网关](gateway.md)、[话题历史客户端](feishu-thread-history.md)、
> [会话与记忆](session-and-memory.md)（会话键与消息发言人）。

## 一、要解决的问题

群话题里**只有 @ 本 bot 的消息**会进入处理（准入判据见
`gateway/group_admission.py`）。于是智能体被 @ 时看到的上下文只有「之前被 @ 的几条」，
话题里其他成员说过的非 @ 消息一条都看不见 —— 回复必然缺前情，而且缺得**毫无提示**。

两种错误补法：

- **每轮拉全量**：话题越聊越贵，且大部分条数早已落库（重复写入 / 重复计 token）；
- **给历史接口加时间窗**：`thread` 容器**不支持** `start_time` / `end_time`
  （见 [话题历史客户端](feishu-thread-history.md)），加了也不会生效，
  却会被当成「过滤没命中」。

本模块的做法：**游标增量**。只在消息 id 上做边界，倒序翻页，命中上次同步到的
那一条就停。

## 二、接口契约（`src/shepherd/gateway/topic_sync.py`）

```python
await sync_topic(
    topic_id,
    session_id=...,            # 落库目标会话（profile × project × topic）
    chat_id="",                # 给定时顺带维护成员姓名缓存
    client=...,                # 注入点：async list_thread_messages(...)；省略 = FeishuThreadClient()
    db_path=None,              # runtime.db 覆盖（测试用）
    page_size=50,
    first_sync_max_pages=4,
    incremental_max_pages=3,
    exclude_message_ids=(),    # 调用方稍后自己落库的消息（本轮 @ 消息）
) -> TopicSyncResult
```

`TopicSyncResult` 的关键字段：

- `ok` —— 拉取与落库是否都成功。**失败不抛**（见 §四）；
- `messages` —— 本次新增并已落库的消息，**按 `create_time` 升序**（当列表用）；
- `fetched` / `stored` / `duplicates` / `excluded` / `pages`；
- `truncated` —— 是否**因页数预算用尽**而没拉全更早的消息；
- `first_sync` —— 本次是否按「首次进话题」预算跑；
- `error` / `error_kind` —— 失败原因（`permission` / `rate_limited` /
  `invalid_thread` / `network` / `api_error` / `storage` / `unexpected`）。

另有运维入口：`get_state(topic_id)`、`ensure_schema(path)`、
`upsert_members(chat_id, {open_id: name})`、`load_member_names(chat_id, ids)`、
`get_member_name(chat_id, open_id)`、`enabled(agent="")`。

## 三、分页预算与游标

| 场景 | 最多页数 | 最多条数 | 停止条件 |
|---|---|---|---|
| 首次进话题 | 4 | 200 | `has_more=false` / 页数用尽 |
| 已有游标 | 3 | 150 | **命中 `last_message_id` 即停** / 页数用尽 |

- **首次**的判据是「没有状态行 **或** 状态行里没有 `last_message_id`」：空话题也会写
  一条状态行，但它不构成边界 —— 否则空话题永远按增量跑，后来真有人说话时只补 3 页。
- 命中游标的那一条**不含**（它已经落过库），更旧的页一页都不请求。
- 单次抓取内按 `message_id` 去重（消息被撤回 / 新消息插入时，飞书分页可能重复返回）。
- 游标取**本批最新一条**，包括被 `exclude_message_ids` 排除的 —— 排除不等于没看见。
- **已知限制**：页数用尽 ⇒ 中间段不会在后续同步里自动回补（游标已推到最新），
  故 `truncated=true` 必须如实上抛，由上下文标注「更早消息未纳入」。

## 四、落库与失败语义

落库目标就是会话历史（`runtime.db` 的 `messages` 表），这样上下文组装
（`SessionManager.load_messages`）**不需要第二套读路径**：

- `role`：人类 ⇒ `user`；`sender_type` 为 `app` / `bot` ⇒ `assistant`；
- `content`：客户端按 `msg_type` 提取好的纯文本；`deleted=true` ⇒ `[撤回]`
  （内容已不可读，时间线不能出现空洞）；
- `created_at`：用**平台 `create_time`**（秒级转本地时间串），不是入库时刻 ——
  上下文按 `(created_at, id)` 排序，回填的时间点必须是「当时说的」；
- 发言人：`sender_id` / `sender_name` / `sender_type` 一起落库。姓名
  **接口返回值 > `chat_members_cache` > 空串**（不猜名字）；接口给的姓名顺手沉淀进缓存。

**整批一次性提交**（消息 + 游标同一事务）：抓取阶段全部成功才落库。
任何一页失败 ⇒ 一条都不写、游标不动，只 `warning` + `ok=False`。
半截写入 + 游标前移会让中间段永久丢失；不回滚则下次重复插入 —— 两种都比如实
报告失败更坏。调用方拿**库内已有历史**继续（这正是「同步失败必须有降级路径」）。

## 五、表结构（runtime.db）

迁移：`src/shepherd/migrations-runtime/031_topic_sync_state.sql`；运行时自愈副本：
`topic_sync.SCHEMA_SQL`（两者逐字一致由测试守护）。

- `topic_sync_state(topic_id PK, chat_id, last_message_id, last_sync_at, truncated)`
- `chat_members_cache(chat_id, open_id, name, updated_at)`，主键 `(chat_id, open_id)`
  —— 同一个人的显示名按群隔离。

`runtime.db` 不在启动时跑 `MigrationRunner`，写入路径自愈；迁移文件是可审阅契约
与 repair 基线（可重放、幂等）。

## 六、接线（lane 入口）与上下文呈现

接线只有两处：`gateway/group_context.py`（策略与呈现）与
`run_feishu.py::_run_group_item`（入口调用）。引擎（`topic_sync.py`）**不知道**
自己也**不该知道**「lane」「上下文」这些网关概念。

```
lane 开跑 → group_context.sync_for_lane(topic, chat, profile, sm, exclude=(本轮 @))
              ├ 开关关 / 无话题 / 无共享会话 → 直接返回（零动作）
              ├ 最多 2 秒（asyncio.wait_for）→ 超时中止抓取，整批不落、游标不动
              ├ 成功 → 落库（带发言人）；truncated ⇒ 提示「更早消息未纳入」
              └ 失败 → 提示「话题同步失败（kind）」；三种情况都**永不抛**
至管线 ────→ 会话历史（load_messages）已含整个话题 → 【发言人】前缀 → 组装上下文
```

四条口径：

- **只服务共享会话**（`profile × project × topic` 且项目已绑定）。未绑定项目的群
  话题走 per-user 会话（各人各一段），把整个话题写进某一个人的私有会话是错的；
  私聊更是零改动（空话题直接返回）。落库目标由
  `SessionManager.find_shared_session()` **只查不建**给出：会话由管线按路由结果
  创建（风暴熔断闸在建会话之前，提前建会留下「被熔断也有会话痕迹」的空壳）。
- **首条 @ 没有可落库的会话** ⇒ 本轮回填跳过（那条消息本身就是这段会话的第一条），
  下一轮自动补齐；此后每轮都按游标增量。
- **不重写管线已经写过的 @**：每条进 lane 的 @ 消息 id 记进 `group_context` 的有界
  记忆（每话题 200 条），首次同步把它们放进 `exclude_message_ids` —— 不落库，
  但游标照常越过。**已知限制**：这份记忆在进程内存 ⇒ 网关重启后首轮同步可能把重启
  前的 @ 再写一遍（宁可重复也不按内容猜去重：同一句「好的」被吞掉更难发现）。
- **上下文呈现**：共享会话的历史逐条加 `【发言人】` 前缀（assistant 行不加，那是
  本体自己的声音）；历史不完整时，本轮用户消息前加一行「更早消息未纳入」。
  提示**只在开关打开时出现** —— 开关关 = 回到接线前（不拉历史、不写库、不加标注，
  提示文本本身也是行为变化）。

## 七、开关与权限现实

- 开关：`gateway.topic_sync.enabled`，**默认关**（灰度顺序与回滚程序见
  [kb-rollout-canary.md](kb-rollout-canary.md)）（`topic_sync.enabled()` 读不到配置
  时按「关」处理）。关闭 = 回到接线前：不拉历史、不写库、上下文不加任何标注。
- 🔴 `im:message.group_msg` 是**敏感权限**，需应用管理员审批。未获批时群历史调用
  必然 `230027`，本模块如实返回 `ok=False / error_kind='permission'`。
  **模块上线 ≠ 群历史可用**；能力可用性以权限实际获批为准。

## 八、验证方式

```bash
pytest tests/test_topic_sync.py tests/test_group_context.py tests/test_run_feishu_group.py -q
```

- 引擎（`test_topic_sync.py`）：首次 10 条一次补齐且顺序按平台时间、首次 4 页 /
  增量 3 页的截断标记、增量命中游标即停（不请求更旧页）、失败不抛（权限 / 网络 /
  落库，且整批不落）、单次重复 id 去重、撤回存 `[撤回]`、姓名三级优先与缓存沉淀、
  `role` 区分人机、`exclude_message_ids` 不影响游标、空话题写状态、成员缓存幂等、
  开关 fail-closed、迁移可重放且与自愈 DDL 一致。
- 接线（`test_group_context.py`）：话题内 10 条（3 条 @）⇒ 第 4 次 @ 时十条一条不少、
  一条不重；2 秒超时 / 权限失败都只降级（不阻塞、不写库、游标不动）且提示如实；
  `truncated` 标注在进程重启后仍能从库里读回；开关关 = 零动作、零标注；
  `find_shared_session` 只查不建、会话结束后立刻失效。
- 入口（`test_run_feishu_group.py`）：`_run_group_item` **实调用** `sync_for_lane`
  且在 `_process_message` 之前、入参（话题 / chat / profile / 会话管理器 / 本轮 @ id）
  齐全；回填抛异常也不影响处理；未接线的命名空间（其它测试的 AST 提取）跳过回填。

⚠️ 全部基于 fake client，**不触碰真实飞书接口**；真实群历史以 `im:message.group_msg`
获批为前提。**本卡只验证「可验证层」（fake client 注入）**：真实群回填要等权限获批，
不在这一层声明。

