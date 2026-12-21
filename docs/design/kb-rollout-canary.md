# 项目知识库灰度 · Project-KB rollout: four flags, metrics, single-group canary

> 对应代码：`src/shepherd/rollout.py`、`src/shepherd/config_loader.py`（四个开关默认值）、
> `src/shepherd/gateway/core.py`（项目域是否进会话键）、
> `src/shepherd/gateway/group_context.py`（同步指标落点）
> 对应验收：`tests/test_kb_flags.py`
> 上游：`docs/design/project-binding.md`、`project-kb-scaffold.md`、`project-kb-search.md`、
> `project-kb-inbox-curator.md`、`topic-sync.md`
> 阶段：项目归属 + 知识库推进序列的 C10（只做开关 / 指标 / 灰度与回滚程序）

## 一、要解决的问题

前九步把能力一块块做完了：群 → 项目绑定、项目知识库脚手架、检索、收件箱与整理者。
它们单独验证都过，但**一起打开**是一次不可逆的行为变化：

- 群话题会话键多了项目维度（同一话题里多人开始共用一段会话）；
- 被 @ 时会把话题历史回填进会话（多出一次外部 API 调用）；
- 知识库可以被建、被检索、被整理者改写正式区。

灰度要同时回答三个问题，缺一个都不能上线：

1. **只开一个群 / 一只羊**（不是全量）；
2. **开着的时候看得见它在干什么、干得怎么样**（指标）；
3. **出事时 5 分钟内退回**（不靠回退代码 —— 回退本身是高风险动作）。

## 二、四个开关

| 开关 | 默认 | 管什么 | 关 = 回到接线前 |
|---|---|---|---|
| `projects.enabled` | `false` | 项目域是否进会话键（`智能体 × 项目 × 话题`） | 会话键回落 per-user |
| `knowledge.enabled` | `false` | 知识库脚手架 + 检索，**以及 `knowledge` 工具的读入口**（受门禁入口） | 不建目录、不检索；`knowledge` 工具直接返回 `knowledge_disabled`（不读文件、不探测目录） |
| `curator.enabled` | `false` | 收件箱整理（受门禁入口 = CLI 按需 `python -m shepherd.rollout curate`，见 §三） | 一轮都不跑（只进不出） |
| `gateway.topic_sync.enabled` | `false` | 话题历史增量同步（C6 已接线） | 不拉历史、不写库、不加标注 |

命名说明：`topic_sync.enabled` **不是**独立键 —— 唯一真源是既有键
`gateway.topic_sync.enabled`（见 [topic-sync.md](topic-sync.md)）。
再起一个顶层 `topic_sync.enabled` 等于造第二份默认值。

值只写在 `config_loader.DEFAULT_CONFIG`（单一真源）；schema 只登记类型与生效语义
（`bool` / `reload=live` / `writable_by=agent`）。层级与其他开关一致：实例层
（`shared.yaml` / `SHEPHERD_OVERRIDE_*`）→ Profile 层（`profiles/<id>/profile.yaml`），
因此**天然支持按智能体灰度**。

## 三、关闭语义与读取点

`src/shepherd/rollout.py` 是四个开关的**唯一读取点**：

- 读不到（键未声明 / 配置损坏 / 值不是布尔）⇒ **按「关」处理**并留一条 warning
  （每进程每键一次）—— 灰度期宁可不生效，也不要半个功能上线；
- 读不到**不等于**静默：warning 里有键名与 profile。

`knowledge.*` / `curator` 三个模块本身是**库**（只做一件事，不读开关），
所以门禁放在生产入口上。**生产入口有四处**，除它们之外直接 `import knowledge.search`
视为绕过灰度（只允许脚手架与测试这么做）：

| 入口 | 行为（关） | 行为（开） |
|---|---|---|
| `rollout.search_knowledge(...)` | 返回 `enabled=False`，**不 import 检索器** | 调 `search_project` + 记 `search` 指标 |
| `rollout.curate_knowledge(...)` | 返回 `enabled=False`，零写入 | 调 `curator.run` + 记 `curator` 指标 |
| `rollout.scaffold_knowledge(...)` | 返回 `enabled=False`，零副作用 | 调 `scaffold_project_kb`（仍需 `confirmed=True`） |
| `knowledge` 工具（`knowledge/tool.py`） | 入口处返回 `status=error` + `error`/`reason=knowledge_disabled` + `enabled=false` + 可读 `hint`，**不读文件、不探测目录**（连路径都不解析） | 行为与接线前逐字一致（走 `knowledge.search` 的读函数） |

`knowledge` 工具就是**生产的读入口**，所以它自己读开关：入口第一件事调
`rollout.knowledge_enabled(agent=current_profile_id())` —— 同一个键、同一个 `agent`
口径（当前 profile，与下面 `project_domain` 的灰度维度一致），沿用
`load_feature_flag`（`reload=live`，写配置即生效）。

`projects.enabled` 的读取点在网关建会话处：`gateway/core.py` 用
`rollout.project_domain(project_id, agent=profile_id)` 决定**是否把项目域带进会话键**。
判定按 `profile` 做（一条入站可能路由给多个智能体，灰度维度就是「哪只羊」）。

`curator.enabled` 的调用方现状（**诚实口径**，0.4.1）：

- 收件箱整理在框架里**没有自动调度** —— 网关消息、后台循环、cron 都没有调用点；
  唯一的入口是 CLI 按需 `python -m shepherd.rollout curate`（运维可以拿系统 cron
  按需调它，那是运维的事，不是框架行为）；
- `curator.agent` 默认 `null`、项目又没指派 `curator` 角色 ⇒ `curator.run` 直接返回
  `skipped_reason=no_curator`（零写入）⇒ **单独把 `curator.enabled` 打开是 no-op**：
  必须同时给出整理者（`curator.agent` 或项目 curator 角色）；
- 因此「关 = 回到接线前」说的是**这条 CLI 路径**；`enabled=true` 不会让任何自动流程开始跑。

`/new` 的共享会话封存**不看开关**：开关关之前建的共享会话仍然要能被封掉，否则
旧会话永远悬着；开关关时不会再建新的共享会话，所以不存在「偷偷生效」。

## 四、指标

指标是**上线期的读数**，不是产品功能。数据来源只有两处：

1. **事件流**：`$SHEPHERD_HOME/metrics/rollout-YYYYMMDD.jsonl`（追加写、单行一条；
   目录可用 `SHEPHERD_ROLLOUT_METRICS_DIR` 覆盖）。写失败只 `debug` —— 指标是旁路，
   绝不能拖垮消息处理。**不建表**：不为灰度读数改生产库结构。
2. **durable 状态**：`inbox/` 里的提案数、`topic_sync_state.truncated` —— 重启后仍可读。

| 指标 | 来源 | 口径 |
|---|---|---|
| 同步耗时 | `topic_sync` 事件 `elapsed_ms` | `group_context.sync_for_lane` 每轮同步记一条；取 p50 / p95 / max |
| 飞书 API 失败率 | 同上 `ok=false` | `failures / runs`；按 `error_kind` 分桶（`permission` / `rate_limit` / `network` / `storage` / `timeout` / `unexpected`） |
| `truncated` 次数 | 同上 `truncated=true` | 窗口内**发生次数**；另有 durable `topics_truncated`（上次同步被截断的话题数） |
| inbox 积压 | `inbox.pending_count(project)` | 每个项目 `status: proposed` 的条数（读文件，不靠内存计数） |
| 检索 p95 | `search` 事件 `elapsed_ms` | 只统计受门禁入口的检索（含 2 秒上限内的失败） |
| `topic_sync.disabled_by_permission` | 开关状态 | 开关关 ⇒ `1`，开 ⇒ `0` |

最后一条是刻意加的：C0 的结论是群历史权限（`im:message.group_msg`）未获批，
`topic_sync` 必须常关。没有这个读数，运维会把「没开」误读成「同步一直失败」。
真正失败（开了仍 230027）时它体现为 `failures_by_kind.permission` 计数，不再混淆。

读数命令：

```bash
python -m shepherd.rollout status                       # 四个开关的生效值
python -m shepherd.rollout metrics --days 1 --project prj-x   # 文本快照
python -m shepherd.rollout metrics --days 1 --project prj-x --json
```

## 五、单群灰度程序

前置条件（缺一条就不灰度）：

1. C0 的权限结论已确认：`topic_sync` **不随本批打开**（见下「灰度顺序」）；
2. 选中的群**只绑一个项目**（`bind_project` 已绑），且 `project_kb` 已登记；
3. 该群有一个明确的负责人（能回答「这条知识该不该进正式区」）；
4. 群流量低（灰度期读数不被正常高峰淹没）。

**选群口径**：单群灰度只选一个正常在用的项目群 —— 有真实讨论、有一个项目归属、
有人愿意看读数。不选演示群 / 测试群（测不出真实分布），也不选跨项目群
（v1 一群一项目）。具体群名与 `chat_id` 记在内部运维记录里，不进本仓库。

灰度顺序（**不可打乱**）：

1. `projects.enabled` —— 项目绑定与会话键。最底层：后面的知识库定位依赖项目域。
2. `knowledge.enabled` —— 脚手架与检索。先建库（`rollout scaffold --confirm`），
   再在群里做几次真实检索，看 p95 与命中质量。
3. `curator.enabled` —— 收件箱整理。先只 `--dry-run` 看会合并什么
   （`python -m shepherd.rollout curate --project <id> --dry-run`），
   再放开真跑；观察 `merged / rejected / failed` 与积压下降。
   ⚠️ 这是**按需 CLI** 路径：框架没有自动调度（0.4.1 不加调度器），
   且必须同时给出整理者（`curator.agent` 或项目 curator 角色）——
   两者缺一，开了 `curator.enabled` 也看不到任何整理动作（`skipped_reason=no_curator`）。
4. `gateway.topic_sync.enabled` —— **等权限获批后单独一批**，不与前三项同批。
   未获批就开，用户会看到「同步开了但拿不到非 @ 消息」的假象。

每一步的观察窗口内，先看 `metrics` 再看群里的实际回复：

- 失败率 > 20% 或 p95 超过 2 秒预算 ⇒ 停在这一步，回滚该项；
- `inbox` 积压只增不减（且 `curator` 已开）⇒ 查 `skipped_reason` / `failed`，不要加开关；
- `topics_truncated` 持续增长 ⇒ 话题太长，接受标注（这是如实行为）或提高页数预算
  （另一个决定，不要临时改）。

## 六、回滚（目标 < 5 分钟）

回滚只有一种动作：**把开关写回 `false`**。不改代码、不迁移、不回退部署。

```bash
# 实例层（全局）
#   shared.yaml:
#     projects:  {enabled: false}
#     knowledge: {enabled: false}
#     curator:   {enabled: false}
#     gateway:   {topic_sync: {enabled: false}}

# 只回滚一只羊（Profile 层）
#   profiles/<id>/profile.yaml 里写同样的键
```

生效语义：四个键都是 `reload=live`，**写文件即生效**（网关每条消息现读；无需重启）。

按影响面从小到大：

1. 只停整理：`curator.enabled: false` —— 积压继续累积，正式区不再被改写；
2. 再停知识库访问：`knowledge.enabled: false` —— 检索 / 建库入口直接拒绝；
3. 再停项目域：`projects.enabled: false` —— 新会话回落 per-user；
   已存在的共享会话仍可读、`/new` 仍可封存（不会造成悬空会话）。

回滚演练记录（每次灰度前做一遍，实测耗时记在内部运维记录）：

- 演练动作：开三项 → 检索一次 → 翻回 `false` → 确认入口拒绝 + 项目域为空；
- 自动化的等价物：`tests/test_kb_flags.py::test_rollback_drill_under_five_minutes`
  （同一串动作在临时目录里跑，断言 < 300 秒）；
- 人工部分只有两步：写配置、在群里发一条消息确认回复正常。

## 七、验收清单

- [ ] 四个开关默认 `false`；`profile get <id> <key>` 能查到 `live` 与消费者；
- [ ] 关 `projects.enabled` ⇒ 群话题会话键无项目域（`sessions.project_id` 为空）；
- [ ] 关 `knowledge.enabled` ⇒ `rollout search/scaffold` 直接拒绝，零副作用；
- [ ] 关 `knowledge.enabled` ⇒ `knowledge` 工具（`view` / `search`）返回
  `status=error` + `error=reason=knowledge_disabled` + `enabled=false` + `hint`，
  且**不读文件 / 不探测目录**（`kb_search.resolve_kb_root` 不被调用）；
- [ ] 关 `curator.enabled` ⇒ `rollout curate` 直接拒绝，`inbox/` 一条不动；
- [ ] `metrics` 能读出同步耗时 / 失败率 / truncated / 积压 / 检索 p95；
- [ ] `topic_sync.disabled_by_permission` 在 `topic_sync` 关时为 `1`；
- [ ] 灰度群 10 条消息场景（见第八节）全部通过；
- [ ] 回滚演练一次，实测耗时 < 5 分钟并留记录。

10 条消息场景（灰度群内人工发，逐条对照）：

1. 新话题 @ 智能体 ⇒ 正常回复，会话键含项目域；
2. 同话题第二个人 @ ⇒ 复用同一段会话（上下文共享）；
3. 同一人再发一条 ⇒ 仍是同一段会话；
4. 普通问答（不涉及知识库）⇒ 行为与灰度前一致；
5. 问一个知识库里有的问题 ⇒ 命中 `path:line`，引用可回溯；
6. 问一个知识库里没有的问题 ⇒ 如实说没有，不编；
7. `/new` ⇒ 本话题共享会话封存，下一条开新会话；
8. 提一条候选知识（inbox）⇒ 落在 `inbox/`，状态 `proposed`；
9. 整理一轮 ⇒ 提案进正式区，`PROJECT.md` 挂上链接，积压下降；
10. 再发一条普通消息 ⇒ 回复不受整理影响（同步/整理都是旁路）。

## 八、边界

- **不做**自动化调度（0.4.1）：`curator.enabled` 只门禁 CLI 按需
  `python -m shepherd.rollout curate`（运维 cron 调它是运维的选择）；框架里
  没有网关定时接线 / 后台循环 / 事件触发 —— curator 的自动调度是后续卡；
- **不做**按群粒度的开关（开关维度是实例 / Profile；单群灰度靠「该群只路由给一只羊」）；
- **不做**指标持久化到数据库（JSONL + durable 状态足够灰度期读数）；
- **不改**生产库结构（`inbox/` 与 `topic_sync_state` 都是既有落点）；
- **不做**自动回滚（回滚是人的决定，读数只负责报警）。

## 九、验证

```bash
pytest tests/test_kb_flags.py tests/test_kb_tool.py -q
python -m shepherd.rollout status
python scripts/gen-config-table.py --check
```
