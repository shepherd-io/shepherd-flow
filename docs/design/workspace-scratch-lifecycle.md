# 工作区落点与临时区生命周期 · Workspace landing zones & scratch lifecycle

**一句话**：持久文档默认进 `knowledge/inbox/`，临时与交接文件带 TTL，任务完成前必须逐项处置 ——
靠**机制**而不是提示词。

> 面向读者：改工作区 / 知识库 / 完成路径的贡献者
> 前置阅读：[配置与实例管理](configuration.md) §3.1（工作区布局：`team` / `solo`）、
> [项目知识库收件箱](project-kb-inbox-curator.md)（`inbox/` 的候选知识语义）、
> [发布门禁](release-gate.md)（完成路径上的既有守卫）

## 1. 要治的病

智能体把「临时产物」和「持久文档」写在同一个位置，于是：

- 完成一个任务后，workspace 里留下一堆一次性的日志 / 下载 / 草稿，**没人知道哪些还用得上**；
- 需要留下的文档混在里面，跟着临时区一起被清掉，或被手工复制进知识库后**两边都留一份**；
- 「整理一下临时区」只能靠提示词提醒 —— 模型漏一次，就漏一次，没有任何东西会报错。

所以本机制的三条判据都做成**可检查的状态**：

1. 落点由调用方**显式**声明（`kind`），不靠文件名猜；
2. `promote` 是**移动**（源文件消失），不是复制；
3. 完成前临时区必须**逐项处置**（`promote` / `discard` / `defer`），否则拒绝完成。

## 2. 三类落点

工作区根由 `paths.get_workspace_path()` 解析（`SHEPHERD_WORKSPACE` 非空则原样用之；
否则 `workspace.mode=team` ⇒ `$SHEPHERD_HOME/workspaces/team`，`solo` ⇒ 按 profile 分目录）。
三类落点各自有目录、生命周期与语义：

| 落点 | 语义 | 生命周期 |
|---|---|---|
| `knowledge/` | 持久知识（智能体只写 `knowledge/inbox/`） | **永不自动清理**；不进隔离区 |
| `scratch/<owner>/` | 临时产物：日志 / 下载 / 生成图片 / 一次性脚本 / 临时导出 | 默认 24h ⇒ 隔离区 |
| `handoff/<owner>/` | 交给下一个智能体 / 下一个阶段的中间产物 | 默认 7d ⇒ 隔离区 |

`owner` 决定「这是谁的东西」，完成闸门按它逐目录检查：

- `task-<task_id>` —— 任务执行期间的临时产物
- `story-<story_id>` —— 需求单级别的临时产物
- `agent-<profile>` —— 智能体自己的草稿区（不属于某个任务）

**为什么 owner 是必要的**：没有归属就无法回答「这次完成该不该拦」——
检查全部 `scratch/` 会被队友的文件误伤，检查不到任何目录则等于没有闸门。

## 3. 处置状态机

每个文件的状态由**账本里最后一条事件**推导（`workspace/lifecycle.py::entry_state`）：

```
                 write
                   │
                   ▼
              unsettled ──promote──▶ settled（文件已进知识库）
                   │
                   ├──discard──────▶ settled（文件已进隔离区）
                   │
                   └──defer────────▶ deferred ──到期──▶ expired ⇒ 又算未处置
```

- **`promote`**：把 `scratch/` / `handoff/` 的文件移动进知识库（`inbox/`，或 `--to` 指定的
  知识库内目录；给 `project_id` 则进 `projects/<id>/knowledge`）。**源文件必须消失。**
- **`discard`**：把文件移进 `scratch/quarantine/<YYYYMMDD>/<owner>/` —— 是「丢进隔离区」，
  不是 `unlink`：丢错了还有一次捞回来的机会。
- **`defer`**：文件**留在原地**，但必须带 `expires_at`（未来时间）与 `reason`。
  到期后重新算未处置 —— 延后是约定，不是免死金牌。

### 账本（只追加）

`<workspace root>/.events/lifecycle.jsonl`，一行一条事件：
`at` / `action` / `path` / `dst` / `sha256` / `task_id` / `agent` / `reason` / `expires_at`。

- **放在工作区根、不放知识库**：知识库是独立 git 仓库，账本不该混进它的提交历史；
- **只追加**：没有任何重写 / 删除入口，状态靠「最后一条事件」推导；
- **不新增数据库表、不改 Issue 字段**：处置是工作区事实，不是工作项状态。

## 4. 移动语义（promote）

同文件系统用 `os.replace`（原子）+ 目标目录 `fsync`；跨文件系统走
「复制到同目录临时文件 → `flush` + `fsync` → 校验 sha256 → `os.replace` 落位 → 校验目标 → 删源」。
任一步失败都清理临时文件并**保留源文件**：宁可没搬成，不能两边都没有。

目标已存在时：

- 内容相同（sha256 相等）⇒ 这是**重复副本**：删掉临时侧，记 `duplicate`（知识库仍只有一份）；
- 内容不同 ⇒ 默认加 `-2` / `-3` 后缀（不静默覆盖）；收件箱里同名不同内容的**写入**则直接报错
  （收件箱是共享的，不能盖别人的候选）。

## 5. 完成闸门

`workspace/gate.py::require_settled(task_id / story_id / agent)`：检查这些 owner 目录下的
`scratch/` 文件，只要还有 `unsettled` 或 `expired`，抛 `ScratchGateError`
（错误码 `scratch_not_settled`），报告里带**处置清单（有界）**与三种处置的调用方式。

### 有界视图（#148）

`lifecycle.check` 的原始报告保留四份全量清单（`entries` / `unhandled` / `deferred` /
`settled`），仅给内部调用方与 CLI `--json` 使用。**工具响应与闸门拒绝载荷一律走
`gate.bounded_report`**，字段固定为：

- 身份：`ok` / `root` / `owners`
- 精确计数：`entries_total` / `unhandled_total` / `deferred_total` / `settled_total`
- 有界清单：`unhandled` / `deferred` 各前 `MAX_LISTED`（20）条
- 按目录汇总：`by_dir`（目录 → 未处置计数，最多 20 个目录；`by_dir_total` 是目录总数）
- 截断标记：`max_listed` / `truncated` —— 只要任何清单被截断，`truncated` 即 `true`，
  且**始终伴随精确总数**（禁止「截断了却不知道总数」）

`ScratchGateError.report` / `as_dict()`、`tools/issue_flow.py`（`story_flow complete`）、
`kanban/tools.py`（`kanban_complete`）与 `kanban/worker.py` 的阻塞 comment 共用同一
有界视图（`unhandled[:20]` + `unhandled_total` + `truncated`）。拒绝文案
`_blocked_message` 的格式不变（仍列前 20 + 其余计数）。

接入点（都是**智能体侧**的完成入口）：

| 入口 | 行为 |
|---|---|
| `tools/issue_flow.py::complete_handler`（`story_flow(action='complete')`） | 返回 `blocked / scratch_not_settled`，**不调完成服务** |
| `kanban/tools.py::kanban_complete` | 返回 `completed: false`，不写 `done` |
| `kanban/worker.py::Worker.run` | 直接把任务标 `blocked` 并留 comment（**不重试**：重试只会烧预算再撞同一面墙） |

**未接入点（有意）**：`flow/commands.py::complete` / `POST /v1/issues/{id}/transitions/resolve`
—— 接口调用方没有工作区（不是在自己 scratch 里干活的智能体），把服务器本地目录塞进
API 完成语义会让远程调用被本地文件阻塞。它仍受「Task 全完成 + 发布门禁」约束；
工作区一侧用 `shepherd workspace scratch check --story-id <id>` 单独看。

开关：`workspace.scratch_gate`（默认 `true`）。关掉 = 接受「模型可能忘记整理」这个风险。

## 6. TTL 与隔离（三次寿命）

| 阶段 | 默认时长 | 配置键 |
|---|---|---|
| `scratch/` 存活 | 24 小时 | `workspace.scratch_ttl_hours` |
| `handoff/` 存活 | 7 天 | `workspace.handoff_ttl_days` |
| 隔离区存活（进隔离后） | 7 天 | `workspace.quarantine_ttl_days` |

- 过期**先移动**到 `scratch/quarantine/<YYYYMMDD>/<owner>/` 并输出清单，**不直接删**；
- 隔离区从「进入隔离的时间」开始算（账本里的 `quarantine` 事件），不是文件 mtime ——
  否则一个已经放了三天的文件刚进隔离就被立刻删掉；
- 隔离超期才 `unlink`（记 `purge`）；
- `knowledge/` **永不自动清理**；`defer` 未到期不动；
- `scratch` 不参与知识检索、不进备份（备份口径见 [configuration.md](configuration.md)）。

入口：`shepherd workspace scratch sweep`（默认只报告，`--apply` 才动手）/ 工具
`workspace(action='sweep')`。清扫是**调用式**的，不在网关里常驻定时器 —— 谁跑备份 /
巡检，谁顺手跑一次。

## 7. 重复检测

`workspace(action='duplicates')` / `shepherd workspace knowledge duplicates`：

- **同 sha256** ⇒ `same_content`：确定重复。`clean=true` 时把临时侧移进隔离区（不直删）；
- **文件名主干相同、内容不同** ⇒ `edited_copies` / `needs_review`：疑似改过的副本，
  同样进隔离区，但**单独列出待人工复核** —— 它可能是唯一的新版本，不能静默当重复处理。

文件名主干归一化（去掉 `.bak-…` / `- copy` / `(1)` 之类后缀）只用来**发现**，
不据此删除任何东西。

## 8. 配置

四个实例级键（默认值只在 `config_loader.DEFAULT_CONFIG`，schema 见 `config_schema.py`）：

| 键 | 默认 | 说明 |
|---|---|---|
| `workspace.scratch_ttl_hours` | `24` | scratch 过期小时数 |
| `workspace.handoff_ttl_days` | `7` | handoff 过期天数 |
| `workspace.quarantine_ttl_days` | `7` | 隔离区存活天数（到期才删） |
| `workspace.scratch_gate` | `true` | 完成闸门开关 |

TTL 在**每次清扫时**现读（改了不需要重启网关）；闸门开关在**每次完成时**现读。

## 9. 边界（不做的事）

- 不做语义去重：只按 sha256 与文件名主干两类判据；改了内容又改了名的发现不了（整理者的事）；
- 不判断知识内容对不对：合并 / 裁决仍归 `knowledge/curator.py`；
- 不代建项目知识库：`promote --project` 遇到未建库直接报错（建库要显式确认）；
- 不碰 Obsidian vault 与项目知识库的 git 结构：只做文件移动与账本；
- 不在网关里起常驻清扫定时器：清扫是显式调用。

## 10. 验证方式

```bash
python -m pytest tests/test_workspace_lifecycle.py tests/test_workspace_gate_wiring.py -q
python -m shepherd.locales check
bash scripts/check-docs.sh
```

- `tests/test_workspace_lifecycle.py` —— 落点 / promote 移动语义（含跨设备分支）/ 状态机 /
  `check` 与闸门 / TTL 与隔离 / 重复检测 / 账本只追加；
- `tests/test_workspace_gate_wiring.py` —— `story_flow complete`、`kanban_complete`、
  worker 三个接入点的拦截与放行，以及 `shepherd workspace` CLI 的退出码。
