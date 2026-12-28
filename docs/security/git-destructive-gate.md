# 丢弃 / 销毁类 git 闸门 · Destructive git gate

> 实现 · Implementation: `src/shepherd/security/self_guard.py`（v2.9）
> 相关 · Related: [self-guard.md](self-guard.md)（自我防护总览）、[developer-mode.md](developer-mode.md)（身份判据）

## 一、这是什么

`terminal` 工具在命令执行**前**过一遍 SelfGuard。其中 git 相关的判据有**两个正交维度**：

| 维度 | 回答的问题 | 何时生效 |
|---|---|---|
| **框架自我保护**（v2.7 / v2.8） | 会不会**改坏框架仓** | 命令里出现框架仓库 / 保护目录 / 保护文件时 |
| **保护工作不丢**（v2.9 · 本文） | 会不会把**未推送的提交 / 未提交的改动**弄没 | **任何仓库**（不限于框架仓） |

本文只讲第二个维度。一句话口径：

> **丢弃未推送的提交、未提交的改动、stash、引用 ⇒ 需要人类确认；不可逆且无日常用途的 ⇒ 直接拒绝。**
> 这道闸门挡的是**意外与顺手**，不挡**蓄意绕过**（见 §五 已知残留；蓄意绕过的防线是审计 + 事后追责）。

## 二、两档处置

### deny（拒绝，不给审批机会）

无合法日常用途、且一次误用即不可逆：

- `git filter-branch …` —— 重写历史，旧提交对象被销毁

### approval（人类看一眼）

有合法用途，但会丢东西：**任何身份一律审批**（`developer_mode` / `platform-admin` 都不豁免）。

- `git reflog expire --expire=now --all` **＋** `git gc --prune=now`（同一条命令里，**#242**）——
  先作废「本地的后悔药」（reflog），再销毁不可达对象 ⇒ **连抢救通道一起铲掉**。
  v2.9 曾把这一组合放进 deny（无审批机会）；**0.8.0（#242）改到审批档**：两条**单独**出
  本来就是审批，合起来却没有审批通道只会让收尾的写法此路不通。改后判决与「拆成两条
  命令」一致（都是审批）；**不设「干净」豁免**、预检不跑，授权卡正文如实写明
  「先作废后悔药、再销毁现场：不可达对象即刻销毁，连恢复通道一起铲掉（不可逆）」——
  分类是它**自己的**形态（action 写明两条），不并进单条 `git reflog expire` 的审批档。

对照（**不拦**）：裸 `git gc` / `git gc --auto` 与带保留期的 `git gc --prune` 一律**放行**
—— 出厂 `gc.pruneExpire = 2.weeks.ago`，日常 gc 不会立刻销毁刚丢掉的提交；
不带 `now` 的 `git reflog expire` 也按「有保留期」处理 ⇒ 走审批。

## 三、状态层：命中后先做只读预检

判据是**有条件的**（「未推送的分支」「当前有改动的时候」），纯文本看不见仓库状态 ⇒ 必须先探再判。

| 形态 | 预检（只读） | 判决 |
|---|---|---|
| `git branch -D/-d <X>` | `rev-parse --abbrev-ref HEAD` ＋ `rev-parse <X>@{u}` ＋ `rev-list --count <上游>..<X>` | `X` 是当前分支 / 无上游 / 有未推送提交 ⇒ **approval**（写明将丢几个提交 + 首行 subject）；否则放行 |
| `git checkout` / `restore` / `reset --hard` / `reset <ref>` / `clean` | `status --porcelain` | 非空 ⇒ **approval**（写明几个未提交改动 / 几个未跟踪文件）；空 ⇒ 放行 |
| `git stash drop` / `clear` | `stash list` | 有条目 ⇒ **approval**（写明条数）；无 ⇒ 放行 |
| `git update-ref -d` / `reflog expire` / `reflog delete` / `gc --prune=now` / `worktree remove` / `worktree prune` | 不需要 | **一律 approval**（不可逆、无「干净」豁免）。`reflog expire …=now` ＋ `gc --prune=now` 的组合同样是 approval（#242），有自己的 action 与后果正文 |

**预检三条纪律**：

1. 探针**必须只读** —— 只用 `status --porcelain` / `rev-parse` / `rev-list` / `stash list`，
   并在子进程环境里设 `GIT_OPTIONAL_LOCKS=0`（连 `status` 刷新索引那次可选写都不做）
   与 `GIT_TERMINAL_PROMPT=0`（绝不等待输入）
2. 探针必须作用在**目标仓库** —— 依次解析 `-C <path>`、`--git-dir` / `GIT_DIR=`、
   调用**之前**最后的 `cd <path>`；都没有则继承进程 cwd
3. 探针失败（不是仓库 / 路径不存在 / git 不可用 / 超时）⇒ **回落 approval**（fail-closed，绝不放行）

> ⚠️ `GIT_DIR` 不带 `GIT_WORK_TREE` 时，git 把**当前目录**当工作树 —— 探针照此报告
> （所以 `cd /tmp && GIT_DIR=<某仓>/.git git reset --hard` 判定的是 `/tmp` 的工作树状态）。
> 这是 shell 的真实语义，只是**偏保守**，不会漏拦。

## 四、只读形态永远放行

读操作零留痕放行：

- `status` · `log` · `diff` · `show` · `rev-parse` · `grep`
- `branch`（无参 / `-a` / `-v` / `-vv` / `--list` / 建分支）· `reflog`（无参 / `show` / `-N`）
- `worktree list` · `stash list` / `show` · `clean -n` / `--dry-run` · `apply --check|--stat|--numstat|--summary`

## 五、已知残留（不假装堵死）

以下形态**本闸门看不见**，属**蓄意绕过**面（防线是审计 + 事后追责，不是这道闸门）：

- `git -c alias.x=push x` —— 别名间接调用
- 进程内调用：`python3 -c "subprocess.run(['git', 'push'])"`
- 脚本文件里的 push：`bash deploy.sh`
- 底层等价物：`git send-pack`；别的发布面：`gh pr merge` 等
- **拆成两条命令**的 `reflog expire` ＋ `gc --prune=now`：跨命令的组合仍看不见，但每条各自
  判定**都是 approval**（#242 之前组合是 deny ⇒ 拆开反而更松；现在两边一致，不再是分档差异）
- 早于本闸门启动的进程（闸门随进程加载，重启后才生效）
- 文本层对**引号内文本**仍可能误报（如 `echo "git reset --hard"`）—— 只读命令的文本里
  出现这些字样会被当成形态命中，代价是一次多余的审批，方向是 fail-closed

## 六、与既有判据的合并原则

新档与既有判据**只收紧、不放松**：合并时取**更强的一档**（deny > approval > allow），
平档保留既有判据（既有行为逐字不变）。既有 deny（例如框架仓写操作对标准档）**连探针都不跑**。

因此这些既有闸门**一条都没放宽**：远程推送、保护文件（凭据 / 密钥 / 审计库 / 框架内置 SOUL）、
自服务管理、自进程管理、机器级操作、`cron` 命令行绕过后门。

## 七、命令层识别（v2.9 修复的识别 bug）

调用定位的旧写法是「`\bgit\b` 起、到段末为止」—— 路径里的 `.git` **也构成词边界**，
于是 `GIT_DIR=/repo/.git git push` 从 `.git` 处起匹配，把同一段里**真正的** `git push`
当成它的参数一起吞掉（`finditer` 跳过整段）⇒ 真推送**无审批、无留痕**放行；
`.git/hooks/x git push` 同病（被识别成子命令 `/hooks/x`）。这类前缀是常见写法 ⇒ 属**意外漏拦**。

修法：命中后校验**整词**是否为 git 本体（`basename` 等于 `git`）——
`git` / `/usr/bin/git` 合法；`.git` / `app.git` / `.git/hooks/x` / `--git-dir=…` 非法。
非法命中只跳**一个字符**继续找、**不消费整段** ⇒ 段内真正的调用重新可见。

定位实现**收敛为一份**（`_git_invocations`）：写形态判定、子命令枚举、丢弃销毁闸门共用同一套
子命令识别与全局选项跳过规则（此前同一文件里有两套标准）。
