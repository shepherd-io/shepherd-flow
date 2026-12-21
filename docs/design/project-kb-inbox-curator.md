# 项目知识库收件箱与整理者 · Project KB inbox & curator

> 对应代码：`src/shepherd/knowledge/inbox.py`、`src/shepherd/knowledge/curator.py`
> 对应验收：`tests/test_kb_inbox.py`、`tests/test_kb_curator.py`
> 上游：`knowledge/scaffold.py`（`inbox/` 与模板）、`knowledge/search.py`（`PROJECT.md` 硬上限 /
> `facts.yaml` 形状 / 库定位）、`flow/project_store.py`（`curator` 角色）
> 阶段：项目归属 + 知识库推进序列的 C9（只做提交与整理，不接网关触发）

## 一、要解决的问题

知识库建好了（C7）、能检索了（C8），但「知识怎么进来」还没有答案：

- 让每只智能体**直写** `decisions/` 与 `PROJECT.md` ⇒ 正式区没有裁决，谁都能改，
  MOC 很快就变成聊天记录；
- 让人工搬运 ⇒ 知识进来这件事就卡在「有没有人有空」；
- 让「回答的那只羊顺手整理」 ⇒ 回答与整理是两件事，混在一起的结果是两件都做不好，
  而且**没人对正式区的质量负责**。

所以拆成两半：**提交**是一等公民（任何智能体、一次写文件、不阻塞回答）；
**整理**是独立角色（`curator`），按状态机把候选知识裁决进正式区。

## 二、收件箱：模板、命名、状态机

一条候选知识 = `inbox/` 下的一个 Markdown 文件，文件名 `YYYYMMDD-HHMM-slug.md`，
前置元数据固定六个字段（少一个就在提交时报错，不留半截提案等人猜）：

```yaml
type: decision | pitfall | issue-note | fact
status: proposed
what: "一句话说清这条知识是什么"
why: "为什么要记下来（缺了它，后人无法判断还成不成立）"
evidence: ["话题 id", "消息 id", "文件:行", "命令输出摘要"]
scope: ["模块 / 服务 / 人群"]
suggested_target: "decisions/2026-12-05-xxx.md"   # 可空；只是建议
confidence: high | medium | low                   # 缺省 medium，不吹高
source: "话题 / 消息 / 发言人"
```

状态机（`proposed → accepted → merged / rejected`）落在文件里，不在内存里：

```text
proposed ──accept──▶ accepted ──merge──▶ merged（终态）
   │                    │
   └────reject──────────┴─────────────▶ rejected（终态，带原因）
```

- **跳步拒绝**：`proposed → merged` 是非法迁移（没有 accepted 这一步，就没有「整理者看过
  但还没落盘」的中间态，回滚时无处可退）；
- **终态不再迁**：`merged` / `rejected` 都不能再动 —— 想改就重新提一条（历史可追溯）；
- **低置信直接退回**：`confidence: low` 的提案被拒时把原因写进 `reason` 字段，
  退回是**有说明的退回**，不是静默丢弃。

## 三、整理者的六件事

| 步骤 | 做什么 | 落点 |
|---|---|---|
| 去重 | 内容指纹（`type` + 归一化 `what`/`why` + 排序后 `evidence`）相同的提案归一 | 第一条合并，其余 `merged` + `merged_into` 指向同一目标 |
| 分类 | 按 `type` 落目录；`suggested_target` **只在三个正式目录内**生效 | `decisions/` / `pitfalls/` / `issues/` / `facts.yaml` |
| 提炼 | 提案正文原样成为笔记正文（**不重写别人的话**），前置元数据补齐来源 / 置信 / 指纹 / 提案路径 | 新笔记（`O_EXCL`，永不覆盖） |
| 挂链 | 在 `PROJECT.md` 的「最近沉淀」小节追加一行 Markdown 链接（标题 → 笔记路径 + 一句话结论） | 入口仍是 MOC，不复制全文 |
| 裁决 | `low` ⇒ `rejected`（带原因）；其余 `accepted → merged` | 状态机 |
| 巡检 | 每日：坏提案 / 悬空链接 / 入口超限 / `facts.yaml` 非法 / 陈旧提案；每周：笔记类型完整性 + 孤儿笔记 | 只读报告 |

`fact` 类型要求结构化载荷，避免把散文洗成「已验证的事实」：

```yaml
fact: {"section": "ports", "entry": {"port": 8080, "owner": "gateway"}}
```

缺 `section`（必须是 `repos` / `services` / `ports` / `databases`）或 `entry` ⇒ 本轮
**不合并**、提案留在 `accepted`、报告里记 `failed`（不静默丢、不猜一个空事实）。

## 四、触发与互斥

触发判据（`due_triggers`，纯函数，调用方给「上次跑完的时间」）：

| 触发 | 判据 |
|---|---|
| `batch` | 收件箱 `proposed` ≥ 5 条，**或**距上次批量 ≥ 10 分钟且仍有积压 |
| `lint` | 距上次巡检 ≥ 24 小时 |
| `deep` | 距上次深检 ≥ 7 天 |
| `issue-closed` | 调用方报告「有 issue 关闭」（事件触发，不看时间） |

单项目互斥：`.curator.lock`（`O_CREAT|O_EXCL` + 令牌，脚手架已把它写进知识库 `.gitignore`）。

- 锁在跑时再跑 ⇒ `CuratorLocked`（不是错误排队，是「这轮别重复劳动」）；
- 持有者进程崩了 ⇒ 锁文件 mtime 超过 600 秒视为**过期**，后来者接管并在报告里
  留 `lock_reclaimed: true`（静默接管等于掩盖上一次异常退出）；
- 放锁只删**自己令牌**的那把 —— 锁被别人接管后不能把别人的锁删掉。

### 生产调用方现状（0.4.1 · 诚实口径）

- `curator.enabled`（`rollout.py::curator_enabled`，`reload=live`）**只门禁**按需入口
  `python -m shepherd.rollout curate`（→ `rollout.curate_knowledge`）。运维可以用系统
  cron 调它，但那是运维的安排，**不是框架行为**；
- 框架里**没有自动生产调用方**：网关消息、后台循环、cron 都没有调用
  `curate_knowledge` / `curator.run`（0.4.1 不加调度器；`due_triggers` 是库里的纯函数，
  由调用方给「上次跑完的时间」）；
- `curator.agent` 默认 `null`（见 §五）⇒ **单独把 `curator.enabled` 打开是 no-op**：
  跑一轮也只会拿到 `skipped_reason="no_curator"`（零写入）。必须同时给出整理者。

## 五、没有整理者：只进不出

解析顺序（`resolve_curator_agent`）：

1. 项目角色 `project_agent_roles` 的 `curator`（数据层指派，优先级最高）；
2. 配置 `curator.agent`（实例 / Profile 层）。

框架默认 `curator.agent: null`（`config_loader.DEFAULT_CONFIG`）⇒ **没有整理者**：

- `inbox/` 只进不出，积压**可见**（`pending_count`）；
- `no_curator_notice` 给每日告警文案（有积压才说，没有不打扰）；
- `run(project_id=...)` 直接返回 `skipped_reason="no_curator"`，一个字节都不写。

🔴 **绝不兜底到主智能体**：`curator` 是独立角色，拿回答者或框架编排智能体顶上，等于让
没有被指派的人改写正式知识区。当前服务器环境可以在实例层显式写
`curator: {agent: <整理者 profile 名>}`（那是**人的决定**，不是框架默认）。

⚠️ 与 `curator.enabled` 的关系：两个键**独立**。生产上要真看到整理发生，需要
`curator.enabled=true` **且**有整理者（`curator.agent` 或项目 `curator` 角色），
再由按需 CLI（`python -m shepherd.rollout curate`）跑一轮 —— 单开 `enabled` 是 no-op。

## 六、失败回滚与入口上限

`PROJECT.md` 是入口 MOC，硬上限 2000 token（`knowledge/search.py`）：

- 追加索引**先算 token**，超限 ⇒ 拒绝追加（不为了挂一条链接让整份入口被检索侧拒绝加载）；
- 任何一步失败（写失败 / 回读不符 / 超限）⇒ **笔记删除 + 入口逐字复原**，
  提案停在 `accepted`，报告 `failed` 并给原因；
- 这是「整理失败可回滚」的全部实现：正式区要么是本轮之前的样子，要么是本轮完成的样子，
  不允许「笔记写了、入口没挂」这种半截状态。

`facts.yaml` 的合并同样先改文本、再 `yaml.safe_load` 验证、后落盘：验证不过就中止，
原文件不动（人工维护的注释与其它分区不丢）。

## 七、不变量

| 不变量 | 落点 | 为什么 |
|---|---|---|
| 只写 `inbox/` | `inbox._proposal_path`（单段文件名校验）、写操作路径统一计算 | 正式区只有整理者能写，这是「整理」存在的意义 |
| 永不覆盖 | 提交与笔记都用 `O_CREAT|O_EXCL`；`PROJECT.md` 只追加 | 盖掉别人的提案 / 笔记是不可恢复的信息丢失 |
| 指纹去重 | `fingerprint_of`；提交时可关（`dedupe=False`），整理时不可关 | 同一件事从两个群提上来仍是同一件事 |
| 状态机严格 | `_TRANSITIONS` | 没有中间态的流程，回滚时无处可退 |
| 单项目互斥 | `.curator.lock` + 令牌 | 两个整理者同时挂链 ⇒ 入口重复行 / 丢行 |
| 无整理者不兜底 | `resolve_curator_agent` 两处都空 ⇒ `None` | 可见的积压好过无声的错误合并 |

## 八、边界

- **不做**知识「正确性」判定 —— 只判能不能合并（格式 / 置信 / 重复）；
- **不做**语义去重 / 向量检索（仍只有字面指纹与全文检索）；
- **不改写**提案正文（引用失真比格式差更糟）；
- **不推** git remote、**不建**目录（建库是 `scaffold` 的事）；
- **不做**自动调度：生产调用方目前**只有**按需 CLI `python -m shepherd.rollout curate`；
  框架不接网关定时 / 后台循环 / cron 触发（C10：四个 flag + 指标 + 单群灰度 runbook，见
  [kb-rollout-canary.md](kb-rollout-canary.md)）。

## 九、验证

```bash
pytest tests/test_kb_inbox.py tests/test_kb_curator.py -q
python -m shepherd.locales check
```

- 提交 → 整理 → `merged` 闭环：笔记落正式区、入口挂链、状态可回溯到提案；
- 重复提交：同指纹只产生一篇笔记，其余 `merged` 且 `merged_into` 一致；
- 低置信：`rejected` + 原因，正式区零改动；
- 无整理者：`run` 返回 `skipped_reason="no_curator"`，积压与入口都不变；
- 入口贴上限：`failed=1`、`project_md_rolled_back=true`、入口字节级复原、笔记已删；
- 锁：并发第二次抛 `CuratorLocked`；过期锁被接管并留痕；
- 巡检：坏提案 / 悬空链接（代码块与行内代码里的**示例**不算死链）/ 超限入口 / 非法 `facts.yaml` 都能报出来；
- 深检：孤儿笔记（入口没链接）与缺前置元数据的笔记都能报出来。
