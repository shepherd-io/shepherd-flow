# 会话、上下文与记忆

> 框架如何维持对话连续性、装配模型上下文，以及让经验在长期使用中沉淀为记忆。
> **面向读者**：修改会话管理、上下文装配或记忆逻辑的贡献者。
> **前置阅读**：[架构总览](../architecture.md)、[网关与消息管线](gateway.md)。

---

## 一、定位

三个相互衔接的子系统：

1. **会话** —— 对话的时间单位与血缘结构：何时复用、何时开新、如何回溯
2. **上下文** —— 每一轮送进模型的完整材料及其预算控制
3. **记忆** —— 跨会话沉淀的事实、画像与经验，以及它们的写入、衰减与共享

设计取向：**会话是连续性的载体，记忆是积累的载体，上下文是二者的当轮投影。**

---

## 二、会话

### 2.1 生命周期

- **复用**：同一用户 + 同一会话渠道，在活跃窗口（TTL）内复用同一会话
- **作用域键**：复用的判据是**三维同时相等**——`profile_id`（哪个智能体）× `user_id`（谁）× `chat_id`（哪个对话）。见 §2.1.1
- **封存**：会话以明确的**原因**结束，而不是无声过期。封存原因决定了下次是延续还是重开：

| 封存原因 | 含义 | 下次行为 |
|---|---|---|
| `ttl` | 闲置超时 | **继承**血缘（自然延续） |
| `token` | 上下文接近预算上限，压缩后开新 | **继承**血缘（自然延续） |
| `manual_new` | 用户显式要求开新会话 | **开新血缘**（用户视其为新起点） |
| `story_switch` | 切换绑定的需求实体 | **开新血缘** |
| `model_suggested` | 模型建议开新会话（用户确认） | **开新血缘** |
| `scope_change` | 作用域键变了（群话题从「按人」切成「按项目共享」） | **开新血缘**（旧段只读） |

**要点**：区分「被动中断」（超时/超预算）与「主动割裂」（用户或业务切换）——前者应可追溯地延续，后者应明确断开。

### 2.1.1 会话作用域键（三维）

> 2026-11-25 · 多智能体接入后补齐

「同一段对话」由**三个维度共同**定义，缺一维就不是同一段对话：

| 维度 | 列 | 回答的问题 |
|---|---|---|
| `profile_id` | `sessions.profile_id` | 哪个智能体在说话 |
| `user_id` | `sessions.user_id` | 是谁 |
| `chat_id` | `sessions.chat_id` | 在哪个对话（DM / 群 / 网页标签） |

**为什么必须加 profile**：飞书入口的身份键已从 `open_id` 改成跨应用统一的 `uid`（见 [unified-uid](unified-uid.md)）。`open_id` 由应用分配、天然按应用隔离；换成 `uid` 之后**所有智能体看到同一个 `user_id`** ⇒ 只按 `user_id` 找会话时，新建的智能体会命中默认智能体（牧羊人）的会话。这是结构性缺陷，不是某次改动的偶发 bug。

**为什么必须加 chat**：同一智能体下，`_db_find_active` / `_db_find_interrupted` 原先只按 `user_id` 匹配，同一个人在另一个对话（尤其群 vs 私聊）里说话会命中同一段会话。

**实现要点**：

- 迁移 `migrations-runtime/027_session_scope.sql`：`sessions.chat_id`（历史行保持 `''`，**不回填**——没有可靠来源，猜一个等于把脏数据固化）+ 复合索引 `(profile_id, user_id, chat_id, updated_at)`。**放在 `migrations-runtime/` 而不是 `migrations/`**：这两条迁移挂的是运行时库的表，文件头声明 `-- carrier-db: runtime`，`MigrationRunner` 对别的已知载体库（memory / flow）整文件跳过（[ADR 2026-11-26](../ADR.md)）
- 冷路径查询（`_db_find_active` / `_db_find_interrupted` / 遗弃会话回收）一律三维过滤
- 热缓存键 `f"{profile_id}:{user_id}:{chat_id}"`
- **路由在会话之前**（`gateway/core.py::_run_processing_pipeline`：③ Route → 按 profile 循环建会话）：归属只有路由回答得了。一条入站路由给 N 个智能体 ⇒ **N 段独立会话**（收尾也按段跑：落库 / 封存 / 刻印 / 审查都带**本段**的 `session_id`）；路由没有结果（就绪通知 / 系统消息）⇒ **不建任何会话**
- `session_bindings` 主键 = `(profile_id, user_id, chat_type)`（迁移 `migrations-runtime/028_binding_chat_type.sql` + 网关自愈换表）；**存量绑定一律作废**（旧行写的时候没有智能体 / 语境维度，回填默认值等于把「串号」固化成「合法的串号」），作废条数记在自愈路径日志里
- `_bound_session` / `_bind_session` 带 `chat_type`；`bound_session(user, profile_id="")` 仍可只按身份查（网页聊天历史不知道 profile），同一个人有多个语境时取最近更新的一条
- `chat_type` 词汇统一为 `dm` / `group`：平台原始值在适配器入站边界归一（飞书 `p2p` 及任何非 `group` 值 ⇒ `dm`，`group` 保持），下游 `sessions.mode` 与 `session_bindings.chat_type` 只见到这两个值

**绑定为什么按 `chat_type` 而不是 `chat_id`**：绑定的目的只有一条 —— **跨通道**连续（飞书 ↔ 网页 ↔ 桌面），不是跨**语境**连续。私聊和群聊是不同受众：把群聊上下文粘进一对一私聊是隐私问题，比丢粘性严重得多。`chat_type` 恰好是「跨通道稳定、跨语境不同」的那一维；`chat_id` 不能进主键 —— 同一个人的飞书 DM 与网页会话 `chat_id` 不同，进主键就杀掉跨通道连续性。

**两条不可复用的底线**：

- 空 `profile_id`（路由之前）**不得复用任何已有会话** —— 只知道「谁」不知道「哪个智能体」，允许复用就是「谁先建谁占坑」。路由前移后，网关在空 profile 下**根本不建会话**。
- 跨 `chat_type` **不得复用** —— 群聊与私聊各自一段，互不覆盖。

**历史行兼容（明确接受，不是 bug）**：`sessions.chat_id = ''` 的老行**不会**被三维查询命中 ⇒ 上线后每个老用户**第一次**说话会新开一段会话（仅此一次；之后按三维键正常复用）。取舍：宁可新开一段对话，也不要把归属不确定的历史粘到新的作用域上 —— 一次新会话的代价远小于串号。`session_bindings` 的存量行同样全部作废（见上）。

### 2.1.2 群话题：项目域共享键（`profile × project × topic`）

> 2026-12-05 · 项目绑定（`project_groups`，迁移 029）落地后补齐

§2.1.1 的三维键在**群话题**里有一处结构性错配：话题本来就是**多人共享的一段对话**，而 `user_id` 进键 ⇒ 同一个话题被拆成 N 段，A 说的话 B 看不见，群里「同一个话题」事实上不连续。

**键的自适应**（只在这一种语境变）：

- **群 + 有话题 + 话题所属群已绑定项目** ⇒ 会话键 = `profile_id × project_id × topic_id`（**不含 `user_id`**），同一话题下所有人共用一段会话
- 其余全部情形（私聊 / 无话题的群聊 / 未绑定项目的群话题 / 网页 / CLI）⇒ 走 §2.1.1 的既有键，**行为与接线前逐字一致**

**「谁说的」从会话键下沉到消息**：共享之后模型必须能分辨发言人，否则会把 A 的话当成 B 说的（「上下文可见」≠「身份可辨」）：

| 列 | 含义 | 来源 |
|---|---|---|
| `messages.sender_id` | 平台侧发言人 id（飞书 `open_id`，与 `human:<open_id>` 同源） | `InboundMessage.sender_id`，缺失时回落 `user_id` |
| `messages.sender_name` | 显示名 | 平台给才填；空串 = 只知道 id |
| `messages.sender_type` | `user` / `bot` / `app` | 飞书 `sender_type`，默认 `user` |

装配期只对**共享会话**逐条加 `【发言人】` 前缀（`_with_speaker`）；`assistant` 行不加（那是本体的话，不是某个成员的话）。历史行这三列不填也不回填 —— 迁移前写入的消息本来就没有发言人维度，猜一个等于把脏数据固化。

**实现要点**：

- 迁移 `migrations-runtime/030_session_project_scope.sql`：`messages` 补三列、`sessions` 补 `project_id` / `generation`（`topic_id` 由本文件幂等补列 —— 它此前只经网关自愈存在）+ 索引 `(profile_id, project_id, topic_id, updated_at)` + 新表 `session_shared_bindings`（PK `(profile_id, project_id, topic_id)`）与 `topic_chat_binding`（`topic_id` PK ⇒ `chat_id`）。运行时自愈（`SessionManager._ensure_binding_table` / `_ensure_message_sender_columns`）与迁移文件逐列同构，`tests/test_session_key.py` 用 PRAGMA 强制比对
- **不 ALTER 既有绑定表的主键**：`session_bindings` / `session_topic_bindings` 的主键在 SQLite 里无法原地改；新建 `session_shared_bindings` 让老库零改动、回滚即丢表
- **项目解析读会话自己的库**：`SessionManager.resolve_project()` 查 `SessionManager.db_path`，不走 `gateway/project_binding.resolve()`（那个用进程级 `paths.get_runtime_db_path()`，会解析到另一张库 —— 「会话在 A 库、项目在 B 库」）
- **话题只属于一个群**：`topic_chat_binding` 做归属校验，`topic` 与 `chat` 不一致**拒绝处理 + 告警**（键里没有 `chat_id`，不校验就是两边争用同一段会话 ⇒ 串群）
- **作用域切换 = 封存不删除**：`scope_change` 只置 `ended_at`（消息一条不动），历史仍可按 id 读，但解析路径不再命中
- **`/new` 在共享话题里 = 重开这个话题**：封掉该作用域所有未封存会话（包括别人发起的），`generation` + 1 记录「这是第几段」
- 未绑定项目**不是错误**：正常状态，回落旧键

**为什么共享键排除 `chat_id`**：话题 `topic_id` 全局唯一且已被 `topic_chat_binding` 钉死在唯一群上；把 `chat_id` 也堆进键只会让「话题被转发/群迁移」这类变更杀掉整段历史，而一致性校验已经承担了防串群的职责。

### 2.2 血缘（Session Lineage）

会话之间用两个字段建立关系：

- **`root_session_id`** — 整条血缘的锚点。所有后代会话都**直接**指向同一个锚点
- **`parent_session_id`** —— 直接父会话（可选），用于还原完整链
- **`end_reason`** — 封存原因（见上表）

**为什么不只用父子链**：链式关联存在断链风险——中间任一环节丢失，整条链就断了。锚点结构让任意后代都能直接回答「我属于哪条线」，不依赖中间环节完整。

### 2.3 重启恢复

网关重启后，**被中断的会话**（未封存但闲置超时）会被主动恢复，而不是按超时规则丢弃——「上次没聊完」和「聊完了很久没来」是两件事。

### 2.4 业务绑定（Story ↔ Session）

血缘之外还有一层**业务聚合**：一个需求实体（Story）可以被多个会话处理（1 : N），例如：

- 同一对话流内多轮续聊（开新会话后继续同一需求）
- 跨会话/跨渠道协作（不同会话处理同一需求）

绑定关系**持久化**并区分作用域：

- `internal` —— 框架内部会话
- 外部协作作用域 —— 经智能体间通信通道关联的外部对话

**两个维度是正交的**：

- **血缘**回答「这条对话从哪来、到哪去」（时间线连续性）
- **绑定**回答「这个需求被哪些会话处理过」（业务视图）

一个血缘链上的多个会话可以绑同一需求；不同血缘链也可以绑同一需求。

### 2.5 会话是唯一不可重建的数据

原始对话记录不可重建——记忆、画像、技能都可以由它推导，反之不行。因此**会话记录只追加、不物理删除**；封存只改变状态，不做清理。

唯一的例外是**空壳会话**（`profile_id=''` 且 0 条消息、未封存）——它们是「先建会话 → 路由 → 回填」没回填成功的启动残留，从来没有内容写入，删除不损失任何对话记录（见 §2.1.1 与迁移 `027`）。

### 2.6 跨 profile 只读会话检索（session_search）

「定时巡检型」成员需要周期性回看自己（或指定范围）的历史会话做归纳。这条读通道由工具
`session_search` 提供（`src/shepherd/tools/session_search.py`）。

**形状：关键词检索，不是 SQL 通道。** 参数只有关键词 / 目标 profile / 角色 / 时间范围 / 条数 /
`session_id` / `mode`（两个维度见下）；
不接受 SQL 文本，也不接受库路径（库路径走 `paths.get_runtime_db_path()` 这一条出口），
查询语句由工具自己拼并且全部走占位符绑定。与 `db_query` 的分工：后者是「白名单库 + 任意只读 SQL」
的通用勘探工具，本工具是**只能查会话**的窄面。输入文本像 SQL（首词是语句词、或引号外出现 `;`）
一律拒绝，判据借用 `src/shepherd/tools/db_query.py::validate_sql` 的只读思路，但不复用它的
任意 SQL 面。

**可见范围：默认最小。** `profile` 缺省 = **调用者自己**；要查别人，那个 profile 必须出现在
**调用者** Profile 配置的 `capabilities.session_search_allow` 名单里（缺省 `[]` ⇒ 只能查自己）。
名单在装配注册表时读入并由 handler 闭包持有，**不在** `input_schema` 里 —— 模型既不能给自己
扩权，也不能替别人决定谁能看自己。写错形状（不是列表/逗号串）按「只能查自己」处理并在 stderr
吭声：权限面读错方向时宁可少看，也不能静默变成「能看别人」。

**强制过滤走 JOIN。** 查询的 WHERE 第一条永远是 `s.profile_id = ?`，且经 `JOIN sessions`
（不是只按 `messages.content LIKE` 扫全表）——漏掉这一层就是跨 profile 泄露。连接用
`file:…?mode=ro` 打开：只读是**连接级事实**，不是「本工具承诺不写」。

**两个维度：`session_id` 过滤 + `mode=sessions` 会话列表。** 缺省仍是 `mode="messages"`
（按关键词 / 时间列**消息**，既有语义不变 —— issue 里「无 query 即 sessions」的建议因兼容性
不采用：会话列表需要显式点名 `mode`）。

- **`session_id`（仅 `messages`）** —— 精确到一条会话，只返回该会话的消息；空 `query` +
  `session_id` ⇒ 该会话最近的消息。它**不放宽可见范围**：`s.profile_id = ?` 仍是第一条 WHERE
  子句，点名别人 profile 的 `session_id` 查出来是**无匹配**（与既有拒绝/无可见策略一致，不泄露
  该会话是否存在）；`session_id` 也不可能绕过 `capabilities.session_search_allow`。形状不合法
  （空白 / 通配符 / 超 128 字符）显式报错。可与 `since` / `until`、`role` 自由组合。
- **`mode="sessions"`** —— 返回当前可见 profile 的**会话摘要**：`session_id`、`profile_id`、
  `platform`、`title`、`message_count`（相关子查询实算，不依赖可能漂移的计数列）、
  `created_at`、`updated_at`；按最近活跃（`updated_at`）倒序，`limit` 沿用工具上限（≤ 50，
  缺省 20）。`since` / `until` 在这一模式下比的是 `s.updated_at`。`query` / `role` /
  `session_id` 与 `mode=sessions` 同时给 ⇒ **显式报错**（不静默忽略）；未知 `mode` 同样报错。
  `profile` 可见性规则与 `messages` 完全相同（`session_search_allow` 门禁先行）。

**输出裁剪（一律明说）。** 单次 ≤ 50 条、`content` 每条 ≤ 500 字符（标注「已截断」）、
`title` 每条 ≤ 200 字符（同样标注）、总输出 ≤ 8000 字符（标注「仅显示前 N 条」）；超出 limit
时额外提示「还有更多命中 / 还有更多会话」。每条消息命中带
`profile_id / session_id / 消息 id / 时间 / role / 片段`；每条会话带
`profile_id / session_id / platform / message_count / created_at / updated_at / title`。

**时间边界（`since` / `until`）。** 两端都**含端点**（SQL 用 `>=` / `<=`），按**服务器本地时区**
解析（与 `messages.created_at` 的 `datetime('now','localtime')` 同一基准）。三种写法：

- **绝对**：`YYYY-MM-DD`、`YYYY-MM-DD HH:MM[:SS]`（`T` 分隔也认）。只给日期时 `since` ⇒
  当天 `00:00:00`、`until` ⇒ 当天 `23:59:59`；不存在的日期（`2026-02-30`）算解析不了。
- **日历词**：`today` / `yesterday` —— `since=yesterday` ⇒ 昨天 `00:00:00`，
  `until=yesterday` ⇒ 昨天 `23:59:59`。
- **相对时长**：`Nh` / `Nd` / `Nw`（正整数 + 单位，大小写不敏感）。
  `Nh` **精确到秒**（`now - N 小时`，截掉微秒）；`Nd` / `Nw`（`1w = 7d`）**按自然日对齐且含今天**：
  `since=7d` ⇒ 含今天的过去 7 天起点（`today-6` 的 `00:00:00`），`until=7d` ⇒ 第 7 天前那一天的末尾
  （`today-7` 的 `23:59:59`）。于是 `since=1d` ≡ `since=today`、`until=1d` ≡ `until=yesterday`，
  且 `since=Nd` 与 `until=Nd` 两份结果不重叠也不留缝。

**解析不了就报错，不静默。** `0d`、负号、小数、未知单位（`1m`）、乱码、不合规的绝对写法
都返回 `❌ 非法 since/until: <原值> —— 可用格式：…`（逐条列出可用格式），**绝不**丢掉参数变成
「无过滤」。这一条不是洁癖：事故现场（#459）的形态正是「猜错日期 ⇒ 0 命中却看着像正常结果」，
静默把这种误判变成无法自证的假阴性。schema 与工具 description 同步写明相对写法（模型不用自己算日期）。

**装配点。** `src/shepherd/core/loop.py` 的装配段：`_apply_allowed_tools` 在**白名单早退之前**
调用 `_register_session_search`（唯一同时拿得到「调用者归属」与「Profile 配置」的地方），
归属与名单在那里绑定一次。声明标 `conditional=True`（`src/shepherd/tools/session_search.py`）：
``capabilities.allowed_tools`` 给了名单却未点名本工具时它不装，此时「声明在进程里、基座注册表
里没有」是设计而非漂移 —— 与 `remember` 同一条纪律。

**为什么不是布尔开关。** 查自己这件事对每个成员都该有（巡检的基本读面），收窄的是**范围**，
不是**有无**；因此没有 `capabilities.session_search` 这样的开关键，只有一个名单。

---

## 三、上下文装配

### 3.1 装配成分

每一轮送进模型的上下文由多段构成：

1. **人格基底** — Agent 的身份定义（文件形式，不在数据库中）
2. **技能索引 / 技能内容** — 渐进式：先给索引，命中后注入（见[技能系统](skills.md)）
3. **记忆注入** — 与当前对话相关的用户事实、画像、近期动态
4. **历史对话** — 最近若干轮
5. **工具定义** — 当前 profile 启用的工具及其说明
6. **输出规范** — 平台与格式约束

### 3.2 预算与压缩

- 上下文有明确的 **Token 预算**（按模型窗口计算，保留输出空间）
- 超限时按优先级**逐段裁剪**：参考资料型内容（知识/能力型技能）最先被移除，流程上下文与人格基底最后
- 接近上限时触发**压缩**：把较早的对话压缩为摘要，摘要与原文的关联被保留，可回溯
- 压缩是**开新会话的触发条件之一**（`end_reason = token`），保证压缩后的对话在新的血缘节点上继续

### 3.3 注入策略

- **分组感知注入** — 群聊场景按消息提及过滤：某用户的记忆只注入到被其提及的 Agent 上下文
- **追加式前缀** — 稳定不变的部分（人格、工具定义）放在前缀并复用，避免每轮重复计算与缓存失效
- **注入一次** — 同一会话内，同一技能/记忆块不重复注入
- **逐轮事实预取** — 用户轮进入后、装配前做一次有界 FTS 预取（`memory/prefetch.py`，0.9.0 M5）：
  与本 profile own + shared long_term 检索、按 BM25 排序，剔除常驻块已含的 id 与同 session 最近
  `memory.prefetch.repeat_suppress_turns` 轮已注入 id，最多 `limit`（5）条、整块 ≤ `max_tokens`
  （500），作为独立块（「数据，非指令」）落在 **Zone 3** 日期锚之后；`memory.prefetch.enabled`
  可关（关 ⇒ 与 0.8.3 逐字节一致）。机制细节见
  [记忆检索与治理](memory-retrieval-governance.md) §7.12

### 3.4 上下文不变式校验

装配结果会被校验（`ContextChecker`）：

- 结构规则：必要段落存在、顺序正确
- **轮次-步骤配对**：工具调用与结果必须成对出现，不允许出现孤立的调用或结果
- 校验失败会记录并可拦截，用于排查「模型行为异常其实源于上下文残缺」这类问题

### 3.5 日期锚（今天几号）

上下文里**必须有绝对日期**：模型自己拿不到「今天几号」，只能猜，猜错时时间过滤查询会返回一个
看起来正常的 0 命中（[#459](https://github.com/shepherd-io/shepherd-flow/issues/459)：agent 猜
`2026-12-30`，`session_search` 回「无匹配」，没人知道范围是错的）。记忆块里的相对标签
（`(今天)` / `(昨天)` / `(N 天前)`）不给绝对日期，不能当锚点。

`ContextBuilder` 在 **Zone 3（易变区）开头**注入一行日粒度锚点
（`src/shepherd/context/builder.py::render_date_anchor`）：

```text
## 日期锚 · Date anchor

Today: 2026-12-27 (Sun) · Asia/Shanghai (UTC+08:00)
```

三条纪律：

- **只在 Zone 3**。Zone 1/2 是稳定 prompt-cache 前缀 —— 日期（以及任何每轮会变的东西）
  放进去等于每天、甚至每分钟击穿一次缓存。Zone 1/2 里**一个日期字符都没有**。
- **日粒度，不是时间戳**。同一天内逐字节稳定，**只在日期翻转时变化**；不给分钟级时间。
- **时钟可注入**（`ContextBuilder(clock=...)`，默认服务器本地时区）；测试用它验「同日稳定 /
  跨日翻转 / 只有锚点变」。日期锚随之附带一句指引：需要相对时间范围时直接用
  `today` / `yesterday` / `Nh` / `Nd` / `Nw`（见 §2.6），不要自己推算日期。

---

## 四、记忆系统

### 4.1 数据分类

| 数据 | 存哪 | 说明 |
|---|---|---|
| 会话记忆 | 会话表 | 原始对话，唯一不可重建 |
| 用户记忆 | 记忆表（用户作用域） | 关于用户的离散事实与偏好 |
| 本体记忆 | 记忆表（本体作用域） | Agent 自身对世界的认知 |
| 用户画像 | 画像表 | 由用户记忆归纳出的结构化模型 |
| 人格 / 灵魂 | 文件 | 身份定义，不在数据库 |

### 4.2 刻印与印记分离

- **刻印（引擎）** — 闸门、画像归纳、周期整理、群聊感知。**框架固定，不可替换**
- **印记（存储）** — 记忆的持久化实现（默认内置存储）。**可替换**为外部记忆引擎

**为什么要分离**：如果把加工逻辑耦合进存储实现，替换存储引擎时框架智能会一起丢失。分离后，更换后端只影响「存在哪」，不影响「怎么提取、怎么归纳、怎么衰减」。

### 4.3 单库共享

所有 Agent 实例**共享同一份记忆存储**（而非各自独立库）。这让以下能力天然成立：

- 不同 Agent 看到同一用户的共享画像
- 跨 Agent 的记忆矛盾检测成为可能
- 用户不必对每个 Agent 重复表达偏好

代价与边界：该设计假设实例运行在同一环境；若需要物理隔离，可通过切换到外部印记后端支持（非当前目标）。

### 4.4 三层记忆与衰减

```
闸门提取 → 短期记忆 → 衰减记忆 → 长期记忆
             (0-7天)    (7-90天)    (稳定期)
                  ↘ 衰减到阈值 → 外存归档
```

- **短期记忆**：新提取的事实，处于试用期；周期检查时长期未被验证则降权
- **衰减记忆**：短期期满后进入；每次被新的对话证据**验证**则重置衰减计时；连续未验证则持续降权，低于阈值归档。0.8.2 起该承诺落在 `ImprintBackend.update_evidence`：命中即同时把 `decay_started_at` 置为当前时刻（与 `promote_tier` / `apply_decay` 同一时间格式），`evidence_count` 仍 +1；旧库缺该列 ⇒ 跳过该列（no-op）仍递增，不崩（[记忆检索与治理](memory-retrieval-governance.md) §3.4.1 / §3.4.2）
- **长期记忆**：从衰减记忆中稳定下来的记忆；**不再衰减**；降级需**人工确认**（不可自动降级）
- **外存归档**：不参与注入，按需全文检索；永久保留，不衰减（0.9.0 M3 起有工具入口：
  `memory_search(source='archive')` 走 `memory_archive_fts`，只 own profile，见
  [memory-retrieval-governance.md](memory-retrieval-governance.md) §7.9）
- **晋升先于衰减（0.8.1 · #533 已落地）**：`MemoryCurator.run_weekly()` 先跑「短期 → 衰减」晋升（>7 天且 confidence > 0.3），再跑 `_decay_short_term()` —— 后者会对剩余短期行 ×0.70 衰减并把 `decay_started_at` 重置为当前时刻；旧顺序（先衰减后晋升）在同一轮里抹掉 7 天条件，`short_to_decay` 结构性恒为 0、衰减层永远为空。晋升行保留置信度、14 天衰减时钟从晋升时刻起算（同轮不会被再次处理）；其余短期行仍走 ×0.70 衰减路径；`long_term` 不受影响，重复运行幂等。

**核心思想**：记忆的价值由「反复被验证」而不是「被写下」决定。衰减是常态，晋升要靠证据。

### 4.5 闸门（Gate）

从会话中**提取**记忆的唯一入口是闸门，而不是每轮对话都写：

- 从会话中提取候选记忆（事实三元组），标注来源：用户陈述 / 观察到 / 推断
- 通过过滤规则（去重、相关度、容量）后入库
- 未通过过滤的候选被丢弃，避免噪声淹没记忆层

另有一条**显式声明**入口：Agent 给自己写自有长期记忆（`remember`，见[记忆写入通道](memory-write-channel.md)）。两条入口通向的层不同 —— 闸门产出默认是短期记忆、靠被验证晋升；显式声明直写自有长期记忆、且不写共享层。

### 4.5.1 闸门前的规则筛（零 LLM 门）

闸门每轮都会被唤醒，而一次 LLM 提取的成本与「这一轮到底有没有新东西值得记」无关 —— 寒暄、确认、纯状态回报同样会触发一次完整提取。因此在调 LLM 之前先过一道**纯 Python 的规则门**（`src/shepherd/memory/prefilter.py`）：

**规则是「门」，LLM 是「筛」**：门只回答「这次值不值得调 LLM」；提取什么、记不记，仍全部由闸门的 LLM 判定。因此 **门宁可放过，不可错杀**。

| 层 | 判据 | 结果 |
|---|---|---|
| Layer 0 · 硬跳过 | 轮数 < 2 / 纯寒暄 / 距上次刻印过近且无新信号 | 直接跳过，不调 LLM（**显式记忆指令不受本层否决**） |
| Layer 1 · 打分 | A 记忆指令 +10 · B 异常 +5 · C 短会话/寒暄/过近 +1 · D 具体形状（路径、URL、API、数字+单位、时间）+3 · E 纯状态回报 −5 | 得分 ≥ 8 才过门（A 命中即过门） |
| 兜底 | 连续 N 次（默认 5）评估至少抽取 1 次 | 强制过门 —— **不允许永远跳过** |
| Layer 2 | 只有过门的会话 | 才调 LLM 提取 |

- **中英对等**：规则表里同一语义的中英模式必须成对出现（缺一边直接断言失败），避免只认中文或只认英文
- **可观测**：每次跳过 / 进入都带层级、得分、命中项记一条日志；`stats()` 给出评估数、放行数、**拦截数**、兜底数与命中分布，最近决定可被查看 —— 拦截数因此是真实指标而不是恒 0
- **可开关 / 可摘除**：`memory.prefilter.enabled: false`（或 `MemoryGate(prefilter_enabled=False)`）⇒ 本层完全不参与，回落「每次都抽」，行为逐字回到本层之前
- **置信度闸门唯一真源**：`MIN_CONFIDENCE = 0.7` 同时渲染进提取 prompt 与代码侧过滤 —— 两处不可能再漂移（此前 prompt 写 0.7、代码按 0.5 拦 ⇒ 代码永远拦不到 ⇒ `filtered` 恒 0）。被拦掉的条数如实拆成「低置信 + 格式不合法」；`max_candidates` 是**限流**（取前 N 条，不按置信度排序），被截断的条数记 `truncated`

### 4.6 容量与整理

- 容量是**软保护**：达到上限时给出压力信号并触发整理，而非硬性拒绝写入
- **周期整理（Curator）**：扫描记忆做衰减/晋升/去重/归档，产出整理报告
- **compaction（0.9.0 M6 · #538-a）**：`run_weekly()` 第 8 步（画像阶段之后）仅在
  `memory.compaction.enabled=true`（默认 **关**，灰度）时把短期 / 衰减观测按
  `(agent_profile, scope, user_id, predicate 根段, category)` 簇归纳成 `category='pattern'` +
  `source='curator'` + `predicate='pattern.<category>.<root>'` 的长期行（幂等原地更新 +
  `derived_from` 边；不删源行、不覆盖 gate 行）；每个 user 独立成簇（pattern 的 `user_id` 恒为该簇
  真实值，`scope='agent'` ⇒ `NULL`），每个 category 占自己的 predicate 命名空间（同根不同 category
  不互相覆盖）；阈值 `memory.compaction.min_observations`（默认 3，且至少 2 个
  不同 object）、窗口 `memory.compaction.window_days`（默认 28）；失败只 warning 进
  `report.compaction_errors`。详见[记忆检索与治理](memory-retrieval-governance.md) §7.11
- **expiration（0.9.0 M7 · #538-b）**：`run_weekly()` 第 **0** 步（衰减 / 晋升之前）、默认
  `memory.expiration.enabled=true` 时扫 `status='active' AND expires_at IS NOT NULL AND
  expires_at <= now` → 逐条 `archive_to_external(reason='expired')`（副本进 `memory_archive`，
  `memory_search(source='archive')` 可检索；不物理删除、不追溯旧行、不按 tier 推算）；幂等、
  单条失败不阻塞其余，失败只进 `report.expiration_errors`。详见
  [记忆检索与治理](memory-retrieval-governance.md) §7.13

### 4.7 共享记忆

记忆可标记为**共享**，带作用域：

- 作用域限定可见范围（避免越界读取）
- 写入时做**重复检测**（重复内容拒绝或合并），判据是
  `scope + predicate + object + source_agent` —— **必须带 scope**：同一句话发给两个
  目标是两条不同的记忆，缺了 scope 会让第二个目标的行永远不存在而工具仍报成功
- 共享层还承载轻量**信号**：供其他 Agent 感知（谁在做什么、有什么新产出），是协作的被动感知通道

### 4.7.1 共享信号的读模型：两个读源、两个 keyset 游标

`write_signal` 写两处：`memories(layer='shared')`（信号本体，带 `target_agent`）与
`shared_memories`（v1.2 作用域模型，供游标查询）。读侧因此有两个源，而它们的
**id 域与时间基准都不同**：

| 读源 | 排序键 | `created_at` 基准 | 游标键 |
| --- | --- | --- | --- |
| `shared_memories` | `rowid` | `CURRENT_TIMESTAMP`（UTC） | `<profile>` |
| `memories(layer='shared')` | `id`（AUTOINCREMENT） | `datetime('now','localtime')`（本地） | `<profile>|legacy` |

规则：

1. **一个读源一个游标**。共用一个游标时：只有 legacy 行 ⇒ 游标不动，前 20 条每轮
   重复注入而第 21 条以后永远读不到；一旦有 v1.2 行推进了游标，时间更早的 legacy
   行被整体跳过 ⇒ 永久丢信号。两个源各自推进自己的游标、各自在自己的时间基准里比较。
2. **游标是 keyset，不是时间戳**：`(last_read_at, last_read_id)` 两列，
   查询用 `created_at > ? OR (created_at = ? AND seq > ?)`。`created_at` 只有秒级
   精度，单值比较会让「同一秒内后写入」的行被永久跳过（`LIMIT` 让它再也读不到）。
3. **排序键是行序号，不是公开 id**。`shared_memories.id` 是随机 uuid，用它当同秒
   排序键时，后插入的行只要有更小的 uuid 就会被漏；因此 v1.2 侧用 `rowid`
   （`SharedMemory.seq`），legacy 侧用 `AUTOINCREMENT` 的 `id`。
4. **游标不倒退**。慢读者不能把游标往回拨（那会让已投递的行再投一次）；
   `advance()` 对倒退输入直接保持原值。
5. **定向信号按收件人过滤**：legacy 查询必须带
   `(target_agent IS NULL OR target_agent = ?)`。写入侧一直有落 `target_agent`，
   读侧漏了这条 ⇒ A 写给 B 的信号会进 C 的完整上下文（隔离边界破损）。
6. **只推进真正读到行的那个源**。没读到的源推进游标 = 伪造进度。

⚠️ **结构性终局（尚未做）**：把 `shared_memories` 定为唯一真源、legacy 读路径删除、
双读变单读 —— 上面第 1、3、5 条会**结构性消失**（不是靠代码正确性维持）。那是
独立的 minor 任务，不在 #15 的热修范围内。

### 4.8 用户画像（辩证模型）

从用户记忆中**归纳**出的结构化模型，分两层：

- **共享层** — 跨 Agent 通用的一致画像
- **切面层** — 特定 Agent 视角下的差异化理解

画像不是简单聚合，而是持续被新证据修正的模型。

**落地（0.8.3 · #537 M1）**：

- **表** `user_profiles`（002 建表）：`layer IN ('shared','agent_facet')`，shared 行
  `agent_profile IS NULL`；部分唯一索引
  `idx_up_unique(user_id, layer, agent_profile, trait_key) WHERE layer='agent_facet'`。
  迁移 **076** 加 `origin TEXT NOT NULL DEFAULT 'legacy'`（`builder` | `legacy` | `manual`）。
- **构建** `memory/profile_builder.py::ProfileBuilder.build_or_update(user_id, agent_profile)`：
  读源头单一 —— 只读 `memories` 里 `scope='user'` + 同 `user_id` + 同 `agent_profile` +
  `status='active'` + `category<>'signal'`；不读 `scope='agent'` 的自身记忆、不跨 user、
  不跨 profile。LLM 归纳 → 事务 upsert `agent_facet`（`ON CONFLICT … DO UPDATE`），
  **只更新 `origin='builder'` 的行**；legacy / manual 行只读保留（不覆盖、不删、不参与
  共识计数）。LLM / DB 失败写 warning、记 `last_error`、返回 `[]`（不谎报成功）。
- **整理** `ProfileCurator.run(user_id)`：同一 user 内 ≥2 个 `agent_profile` 共识的
  builder 切面 → 升级为 shared（`agent_profile=NULL`、`origin='builder'`）；90 天不新鲜的
  builder shared 且新鲜 builder 切面 < 2 → 降级删除。全程带 `user_id`，不跨用户。
- **调度**：周整理 `MemoryCurator.run_weekly()` 第 7 步 `_run_profile_stage` —— 只处理
  「有变化的 (user_id, agent_profile)」（记忆 `MAX(updated_at)` 晚于画像行才调 LLM）；
  开关 `memory.profile.enabled`（默认 **true**）与上限 `memory.profile.max_llm_calls`
  （默认 3，0 = 不调）每轮经 `config_loader` 读；LLM callable 由
  `cron/scheduler.py::_run_curator` 的 `_curator_llm_callable()` 注入（`LLM.from_merged_config`；
  无 profile / 构建失败 ⇒ `None` ⇒ 画像跳过，记忆整理照常）；画像失败只进
  `report.profile_errors`，不入 `report.errors`。
- **注入读路径**：`context/builder.py` 位置 7 调 `get_profile_injection(user_id, agent_profile)`
  （只读 SQL，不需要 LLM ⇒ 不再因 `llm_callable` 缺省跳过）：shared ≤10 + 当前切面 ≤5、
  90 天窗口、按 confidence DESC；`context/group_aware.py::_get_shared_profile` 只读该
  user 的 `layer='shared'` 行。
- **迁移自愈**：`076_user_profiles_origin.sql`（`carrier-db: memory`）＋
  `ImprintBackend._init_db()` 按 `PRAGMA table_info(user_profiles)` 幂等补列（生产
  `memory.db` 账本停在载体基线 015，运行期不回跑 016+，两处同改）。
- **既有 18 行旧词表**（`layer` 不在读路径词表内）不猜映射、不改写 ⇒ 默认 `origin='legacy'`，
  读路径仍不渲染。
- **`memories.is_shared`**：是「流程来源的共享标记」（`gate.extract_process` 写入），不是
  「≥2 个 agent 验证」的证据；过时辅助 `mark_shared()` 已删除。

### 4.9 库结构首启（memory.db bootstrap）

`memory.db` 的表有两个来源：**版本化迁移**（`src/shepherd/migrations/`，新鲜安装的权威）与
**幂等自愈 DDL**（`ImprintBackend._init_db()` 兜 `memories` / `memory_archive`，以及 0.9.0 M1
起由 `_ensure_memory_fact_store()` 同口径兜 Fact Store 的 6 张旁表 + `memories_fts` + 三只
同步触发器；`learning/skill_candidates.py` 只兜 `skill_candidates`）。014 的
`shared_memories` / `memory_cursors` **没有自愈建表 DDL**，只能由迁移建出来 —— 所以容器启动 /
源码直跑 / 灾备重建这类「没有人先跑迁移」的路径，以前会运行期 `no such table`。

**建表 vs 补列（两者纪律不同）**：

- **建表**的写手只有两类，判据在 `tests/test_memory_db_first_start.py`（「别的载体的表漏进
  memory.db」立刻抓）：memory 载体自己的迁移（`carrier-db: memory` —— 014 建 `shared_memories` /
  `memory_cursors`，0.9.0 M1 的 077 建 Fact Store 旁表 / `memories_fts` / 触发器）与
  `_init_db()` 的自愈 DDL。**新增载体迁移必须同构一份自愈 DDL**：生产库账本停在 015，运行期
  永不重跑 016+（§4.9 上文），只有自愈能让老库长出同一套表 / 列（076 的 `origin`、077 的三列）；
- **补列**走幂等自愈：`memory_cursors.last_read_id`（§4.7.1 的 keyset 游标）是后加的，
  生产库账本已过 014 ⇒ 运行期**不会**重跑 014 ⇒ 由
  `src/shepherd/memory/cursor.py::UnreadCursor._ensure_keyset_column` 在首次连接时补
  （与 `memory_archive.archived_at` 的自愈同口径：迁移文件是新装的契约，自愈只修既有库）。
  014 里的 `CREATE TABLE` 已带上该列，**改一处要改两处**。

入口只有**一个**：`migration_runner.bootstrap_memory_db()`，由 `ImprintBackend.__init__`
在建表之前调用（`scripts/install.sh` 不再另开入口）。它做两件事：

- **账本闸门**：库上 `schema_version` 非空 ⇒ 视为「已首启」，运行期**一条迁移都不跑**，
  只把**载体基线内**仍未应用的条目记一条 WARN（016+ 不统计 —— 它们归别的载体）。
  理由见下一条。
- **首启建库**：没有账本 ⇒ 从 001 顺序跑到**载体基线** `MEMORY_SCHEMA_MAX`（当前 015）：
  001–013 基本 `IF NOT EXISTS`、008/011 的补列有存在性预检、014 自带 `IF NOT EXISTS`
  ⇒ 新库 / 只有自愈表的老库都补齐而不是重建。

**为什么首启只跑到 015（载体基线），而不是跑满 `migrations/` 全部文件**：
`migrations/` 是**所有载体**迁移文件的合并视图（新装 / 测试的权威），015 之后的文件
讲的对象早已搬去别的载体 —— 016+ 的 `sessions` / `cron_jobs` 在 runtime.db，
`requirement_*` / `process_executions` 在 flow.db。跑满全部文件会让新装 `memory.db`
比生产多出 10 张别的载体的表（实测：32 vs 15 张真实表），于是同一个仓库里有两种库
形状：「新装能跑、生产 `no such table`」这类反向错位最难查。文件头 `-- carrier-db`
是更细的机制（见 [ADR 2026-11-26](../ADR.md)），但 32 个基线文件**一个都没声明**
（历史债），逐文件裁定归属会牵出 001–015 里 `sessions` / `messages` 的历史归属 ——
那是独立的归属梳理任务。运行期先钉住「memory 载体建到 015」这一条实测事实：
`MEMORY_SCHEMA_MAX` 上调必须与文件头一起改。

> `profile_registry`（`006` 建表、`013` 补 `capability_domains`）住在 `memory.db` 里，
> 但它是**派生索引**：真源是 `profiles/<id>/profile.yaml`，唯一写手是
> `profile registry rebuild --apply`；`memory.db` 承载它，**不因此**成为 profile 的主数据
> （见 [profile registry](profile-registry.md) §四）。

**为什么不给「已有账本」的库补跑迁移**：账本记的是「这个载体已经是什么形态」。生产
`memory.db` 账本停在 015，而 `sessions` / `cron_jobs` 后来搬去了 sessions.db /
runtime.db —— 补跑 016 会立刻 `no such table: main.sessions`（`story_session_bindings`
挂在 `sessions` 上）。运行期不猜结构归属；要升级走 doctor / install 的显式路径。
同理运行期也**不再刷**「17 条未应用」这类 WARN：016+ 不是「生产库落后」，而是**归属
不同** —— 噪音会让人误判库状态。

**0.9.0 M1（迁移 077）的形态**：`memories` 加三列（`keywords` / `trust_score` / `expires_at`）+
6 张 Fact Store 旁表 + `memories_fts`（FTS5，`content='memories'`）+ `memories_ai` / `memories_ad` /
`memories_au` 三只同步触发器（0.9.3 起 `au` 限定列 `UPDATE OF predicate, object, keywords,
category, agent_profile` —— 非索引列 UPDATE 不再重建 FTS），细节见
[memory-retrieval-governance.md](memory-retrieval-governance.md) §2.5.1 / §7.7。运行期由
`_ensure_memory_fact_store()` 逐句同构自愈（`rebuild` 只在 `memories_fts` 本次新建时执行 ——
老库已有存量行，每次构造 backend 都扫全表不可接受；触发器定义另由 `_ensure_fts_triggers()`
按 `sqlite_master` 校准，旧定义会被 drop + 重建）。

**0.9.0 M2（`remember` 扩展 + 刻印关键词双通道）的形态**：`remember(action='add')` 支持可选
`entities` / `keywords` / `expires_at`（非法直接拒绝、不落库）；刻印提取的第 5 段 `keywords` 只写
`memory_keyword_candidates`（观察层，不进 FTS/检索），`seen_count >= memory.keywords.auto_promote_after`
（默认 2）才转正进 `memories.keywords`（`memory.keywords.max` 默认 12 封顶，超限留观察层）——
自动转正只看 `source='imprint'` 的候选行；显式 keywords 立即确认（`source='explicit'`，`promoted=1`），
显式删除后该行回到 `promoted=0` 但**仍是 explicit**，此后刻印再看到只累加 `seen_count`、不会自动转正
（显式删除 sticky，只有再次显式 add 才恢复）。替换旧条写 `memory_links(relation='supersedes')`，
`forget` 不变。细节见 [memory-retrieval-governance.md](memory-retrieval-governance.md) §7.8。

**0.9.0 M4（`fact_store` 工具 + 事实反馈）的形态**：`fact_store` 是 caller-bound、按 Profile
装配的读/写入口（`agent_profile` 不进 `input_schema`）：只读动作 `search` / `probe` / `related` /
`history` / `entities` 走 `mode=ro` 连接、**零写入**（使用计量仍归 `memory_search`）；安全写动作
`feedback`（`record_feedback` 同一事务追加 `memory_feedback` + 调 `trust_score` ±0.1 clamp，
不动 `confidence` / `evidence_count` / `status` / `updated_at`）、`keywords`（显式确认 / 删除，
立即生效）与 `add` / `update` / `forget`（委托 `remember` 同一 handler，不复制 SQL）。
可见性 = 本 profile own + `is_shared=1 AND tier='long_term'` shared，排除 `category='signal'`。
细节见 [memory-retrieval-governance.md](memory-retrieval-governance.md) §7.10。

**并发**：两个进程同时首启会都读到「没有账本」⇒ 一起从 001 跑。因此整个首启在
`<db>.migrate.lock` 的 `flock` 内完成（独立锁文件，不锁 db 本体；锁随 fd 关闭由内核
释放，不存在死锁）。后到者等前一个跑完，再读到账本 ⇒ 直接跳过。

---

## 五、学习闭环

记忆之外，框架还有一层「从执行中学习」的机制：

- **会话复盘** — 周期性回顾会话模式，识别值得固化的经验
- **技能自举** — 复杂任务的成功轨迹可沉淀为技能（见[技能系统](skills.md)）
- **冲突与矛盾检测** — 检测记忆之间、技能之间、记忆与技能之间的矛盾，报告供修正

三者共同构成框架的**自进化**能力：使用越多，方法与认知越准。

---

## 六、关键决策

| 决策 | 理由 |
|---|---|
| 血缘用锚点（root）而非纯链式父指针 | 避免中间环节断链导致血缘不可查 |
| 封存带原因，原因决定是否继承血缘 | 区分「被打断」与「主动重开」的语义 |
| 会话只追加不删除 | 会话是唯一不可重建的数据，是所有推导的源头 |
| 加工层（刻印）与存储层（印记）分离 | 换存储不丢智能 |
| 单库共享记忆 | 统一画像、跨 Agent 矛盾检测、用户免重复表达 |
| 从会话提取记忆只有一个入口（闸门） | 保证质量与容量可控，避免噪声入库；Agent 显式声明走另一条入口（自有长期记忆，不写共享层） |
| 调 LLM 前先过一道零 LLM 的规则门 | 提取成本与「有没有新东西」无关；门宁可放过不可错杀，且有「连续 N 次必抽」兜底 |
| 长期记忆不可自动降级 | 稳定事实的丢失代价高于保留成本 |
| 上下文裁剪按优先级 + 不变式校验 | 保证「正在做的事」不被参考资料挤掉，且结构完整 |
| 共享信号两个读源用**两个** keyset 游标 | 两张表的 id 域与时间基准都不同，一个游标管两表必然互相污染（重复注入 / 永久丢信号） |
| 共享层写入工具在**启动装配段**绑定后端，绑定缺失即启动失败 | 「靠启动时有人记得调一下」的注入槽没有任何 owner —— 生产路径会静默退化成「工具永远报错但记成成功」 |

---

## 七、代码位置

- `src/shepherd/gateway/core.py` — 会话管理（复用、封存、血缘、恢复）、上下文装配
- `src/shepherd/context/` — 装配器、预算、压缩、注入、索引、不变式校验
  （包 `__init__` 是**惰性再导出门面**：`import shepherd.context.comparator` 不会连带
  装 budget/builder/window。契约与判据见 `docs/contracts/adapter-contract.md` §十二 ——
  2026-12-03 的 `ExecStartPost` 事故就是因为门面 eager 到了 `httpx`）
- `src/shepherd/memory/gate.py` — 记忆闸门
- `src/shepherd/memory/prefilter.py` — 闸门前的规则筛（零 LLM 门：硬跳过、打分、兜底、可观测、可开关）
- `src/shepherd/memory/curator.py`、`capacity.py` — 周期整理与容量管理
- `src/shepherd/memory/profile_builder.py` — 用户画像归纳
- `src/shepherd/memory/shared.py`、`signal_store.py` — 共享记忆与协作信号
- `src/shepherd/memory/cursor.py` — **未读游标**（keyset 两元组、两读源两游标、老库补列，§4.7.1）
- `src/shepherd/tools/write_signal.py` — 共享信号写入工具；`set_backend()` /
  `require_bound()` 由**启动装配段**调用（`gateway/run_feishu.py`、`plugins/platforms/web/runner.py`）
  —— 绑定缺失即启动失败，`src/` 内不存在「忘了接线」的静默路径
- `src/shepherd/migration_runner.py` — 迁移账本 + `bootstrap_memory_db()`（memory.db 首启唯一入口，见 §4.9）
- `src/shepherd/learning/` — 会话复盘、技能自举、冲突与矛盾检测
- `src/shepherd/migrations/` — 会话血缘与绑定关系的 schema 迁移
- `src/shepherd/tools/session_search.py` — 跨 profile 只读会话检索（§2.6：默认只能查自己 + 名单）

---

## 八、验证方式

```bash
# 会话生命周期、血缘与绑定
python3 -m pytest tests/test_session_lineage.py -q

# 群话题会话键（profile × project × topic）+ 消息发言人 + 迁移 030
python3 -m pytest tests/test_session_key.py -q

# 跨 profile 只读会话检索（越权 / 只读 / 裁剪 / 装配）
python3 -m pytest tests/test_session_search.py -q

# 上下文装配与不变式
python3 -m pytest tests/ -k context -q

# 记忆闸门、衰减、共享
python3 -m pytest tests/ -k memory -q

# 共享信号隔离 + 启动绑定（A 写给 B 的信号不进 C；工具调用真的落库）
python3 -m pytest tests/test_shared_memory_isolation.py -q

# 游标 keyset（同秒两条都读到、只读一次；第 21 条不被 LIMIT 饿死；两源两游标）
python3 -m pytest tests/test_cursor_keyset.py -q

# 规则筛（中英双语用例、兜底、可开关、阈值统一）
python3 -m pytest tests/test_imprint_prefilter.py -q

# 逐轮事实预取（范围 / 过滤 / 排序 / 去重 / 预算 / Zone 3 / 降级）
python3 -m pytest tests/test_memory_prefetch.py -q

# 全量
python3 -m pytest tests/ -q
```

实际操作路径：连续对话触发会话复用 → 闲置超时后继续对话（应继承血缘）→ 显式开新会话（应产生新血缘）→ 查询血缘关系与需求绑定是否正确。

---

## 九、已知限制

- **记忆提取依赖闸门质量**：闸门由模型驱动，提取质量受模型能力影响；过滤规则是兜底而非保证
- **衰减参数是经验值**：周期与系数按当前使用强度设定，长期运行后需要依实际数据校准
- **跨环境物理隔离不支持**：单库共享假设同环境部署；跨机场景需外部记忆后端
- **画像更新有延迟**：归纳是周期性作业，不是每轮即时更新
- **规则门是启发式**：按权重表 A 10 / B 5 / D 3 / C 1 / E −5、阈值 8，单 B（仅报错）或单 D（仅路径/时间）不足阈值 ⇒ 这类会话当轮跳过，靠「连续 N 次必抽」的兜底与后续轮次补抽；权重与阈值均可配置
