# 红线复扫（scripts/prepush-redline-check.sh）

`prepush-redline-check.sh` 扫描**未推送范围或未提交工作区**，找出不该公开的内容
（凭据、平台真实长 ID、内部文档编号、团队实例名、本机绝对路径……）。
命中即退出码 1 —— 作为 pre-push 钩子可直接阻断推送；工作区模式则用于**写文档时就检查**。

每次都打印一行 `扫描行数: N`（本次**实际交给内容扫描**的行数）。🔴 **`N = 0` 一律不算通过**：
脚本以退出码 2 报「无待扫内容」—— 空扫描的绿是**空转的绿**（假绿灯），
只有 `N > 0` 的「零命中」才是「扫过」。详见下文〈扫描行数（scanned lines）与「空转的绿」〉一节。

## 快速开始

    # 未推送提交（默认；pre-push 门禁用法）
    bash scripts/prepush-redline-check.sh [repo-path] [base-ref]

    # 未提交工作区: 已暂存 + 未暂存 + 未跟踪（「写文档即检查」用这个）
    bash scripts/prepush-redline-check.sh --worktree [repo-path]

    # 仅已暂存（index）
    bash scripts/prepush-redline-check.sh --staged [repo-path]

    # 全树存量审计（已提交/已推送的当前文件）
    bash scripts/prepush-redline-check.sh --tree [repo-path]

    # 全量: 未推送提交 + 未提交工作区
    bash scripts/prepush-redline-check.sh --all [repo-path] [base-ref]

    bash scripts/prepush-redline-check.sh --selftest
    bash scripts/prepush-redline-check.sh --help

- `repo-path` 默认 `.`；`base-ref` 默认 `origin/main`
- 退出码: `0` 通过（且已扫 `N > 0` 行）；`1` 发现红线；
  `2` 用法 / 环境错误，或**无待扫内容**（扫描 0 行 —— 视为未检查，不是通过）

## 扫描范围（scope）

范围参数**互斥**（一次只能选一个，同时传两个 → 退出码 2）；输出中的步骤序号按所选范围动态编号。

**默认（无范围参数）= 未推送提交 `BASE..HEAD`**（推送门禁语义，保持不变）:

1. 未推送新增行（`git diff BASE..HEAD` 的 `+` 行）→ 通用层 + 私有层模式
2. 未推送 commit message
3. 工作区私有引用归属判定（逐行 `git blame`，区分已推送 / 未推送）
4. 已推送历史 message 仅记录（不追溯）
5. untracked 文件陷阱提醒（amend / rebase 时禁用 `git add -A`）

**`--worktree` = 未提交工作区（已暂存 + 未暂存 + 未跟踪）**:

1. 工作区改动扫描（`git diff --cached` + `git diff` + 未跟踪文件内容）
2. 工作区私有引用归属判定
3. untracked 文件陷阱提醒

- 命中行逐行输出 `文件:行号:`，直接定位到要改的那一行
- **适用场景: 写文档 / 写代码的当下就检查** —— 不等 commit、不等 push
- `git diff` **不含 untracked**，未跟踪文件由 `git status --porcelain -z` 枚举后
  逐个读取内容（`-z` 保证文件名含空格时不截断）；超过 `REDLINE_WT_MAX_BYTES`
  （默认 1 MiB）的文件跳过并在 stderr 明确提示
- 不需要 `base-ref`；基线不存在时「归属判定」步骤自动跳过（不静默，有 `[i]` 提示）

**`--staged` = 仅已暂存（index）**: 只扫 `git diff --cached` —— 「准备提交什么就检查什么」

**`--tree` = 全部已跟踪文件**: 不依赖 diff，直接扫当前 HEAD 工作树；用于查**已提交/已推送的存量**
（例如旧文档里遗留的实例迁移记录）。这是审计模式，不是推送门禁；命中退出码 1。

- 大文件按**文本 / 二进制**分流（与 `--worktree` 里未跟踪文件的 1 MiB 阈值不同）:
  二进制只探文件头部即跳过（`REDLINE_BIN_PROBE_BYTES`，默认 8 KiB 判 NUL 字节，
  **不整读**巨型非文本）；文本照扫，上限 `REDLINE_TREE_TEXT_MAX_BYTES`（默认 16 MiB）。
  原因: 单文件超过 1 MiB 的源码/文档（例: 体量大的模块）曾被阈值挡在审计之外 ——
  「零红线」不等于「扫过它」。

**`--all` = 未推送提交 + 未提交工作区**: 上面两组步骤合并，用于 push 前最终确认

⚠️ 默认范围**不含**未提交改动（这是刻意的：保持 pre-push 门禁语义不变）。
**写文档时请显式加 `--worktree`** —— 否则「零命中」可能只是「没扫」。

## 扫描行数（scanned lines）与「空转的绿」

无论哪个范围，输出都带一行 `扫描行数: N` —— N 是本次**实际交给内容扫描**的文本行数之和：

- 默认（未推送提交）= 未推送新增行（`git diff BASE..HEAD` 的 `+` 行）+ 未推送 commit message 行
- `--worktree` = 未提交工作区改动行（已暂存 + 未暂存 + 未跟踪）
- `--staged` = 已暂存（index）改动行
- `--tree` = 全部已跟踪文件行
- `--all` = 上述三组之和

**判据**：`N = 0` 且无命中 ⇒ **退出码 2**，并打印
`=== 结论: 无待扫内容（扫描 0 行）—— 不得作为「已通过」的证据 ===`。

为什么必须这样：选对范围（`--worktree` / 默认）只解决「扫哪里」，解决不了「有没有扫到东西」。
在「已推送到基线 + 工作区干净」的检出上跑 `--all`，旧版会输出 `RC=0` 而实际扫描 0 行 ——
那个绿是**空转的绿**，把「没检查」伪装成「检查通过」。

⇒ **门禁的绿必须附 `N > 0`；空扫描一律视为未检查，不是通过。**
（退出码 2 沿用「用法 / 环境错误」码位：调用方能区分「有命中 = 1」与「没扫到 = 2」。）

## 词表分层

### 通用层（内置于脚本，随仓库分发）

只放「任何使用本框架的项目都可能踩的坑」:

- 凭据 / 密钥: `sk-` 开头的 API Key、`AKIA` 访问密钥、`PRIVATE KEY` 块
- 平台真实长 ID: `cli_` / `oc_` / `ou_` / `flute_` 前缀 + 长度阈值
- 调试残留: dbg 短横线开关、方括号 dbg 前缀
- 实例迁移执行记录: 备份文件名、`表=行数` 快照、`N 表 → M 表`
  （机制文档可以写「怎么迁移」，不能带某个实例的备份名/行数/表数）
- 绝对 home 路径: `/home/<user>/`、`/Users/<user>/`、Windows 盘符 Users 目录
  （可用 `REDLINE_HOME_PREFIXES` 追加自定义前缀，追加而非替换）
- 占位符白名单: 形如 `oc_xxxxxxxx` 的示例值不算红线

### 私有层（外置文件，不进仓库）

项目 / 团队特定信息: 内部文档编号引用、内部任务编号、团队实例名、
内部部署路径前缀、内部验证用语。

- 路径: 环境变量 `REDLINE_PRIVATE_PATTERNS`，默认 `<脚本目录>/redline-private.patterns`
- **linked worktree 继承**: worktree 不共享被 gitignore 的本地文件 —— 词表缺失时经
  `git rev-parse --git-common-dir` 回退读主 checkout 的 `scripts/redline-private.patterns`
  （`dev-preflight.sh` 与 `pre-push` 同源）。公开 clone 两侧都没有 ⇒ 只跑通用层
- 格式: `<标签名><空格或制表符><正则>`，一行一条；`#` 开头为注释；正则用 POSIX ERE
- 模板: `scripts/redline-patterns.example`（只含占位示例，不含任何真实内部值）
- 标签名以 `@` 开头 = 该条额外用于第 3 步归属判定（适合引用型模式）
- **追加而非替换**: 私有层永远叠加在通用层之上，配置不会削弱通用层
- **缺失不静默**: 未加载私有词表时输出 `[i] 未加载私有词表，仅运行通用规则`

⚠️ 真实词表不要提交 —— `.gitignore` 已忽略 `redline-private.patterns`。

## 豁免机制（redline-ignore）

规则 / 规范文本经常需要**举反例**，而反例本身正好是模式要抓的字符串。
这时不要改写措辞，直接在行内标注豁免。两种写法，逐行生效:

- `<!-- redline-ignore -->` —— Markdown 友好，渲染时不可见
- 行尾 `# redline-ignore` —— 适合代码 / 配置文件

示例（下面两行本身就会命中模式，靠标记放行）:

    - 反例: 见 design-alpha-v1.2 <!-- redline-ignore -->
    config_path = "/home/alice/work/repo"   # redline-ignore

同一行去掉标记 → 立即命中，说明豁免是「逐行显式」而不是全局开关。

限制:

- 仅用于「规则 / 规范文本中展示违规样本」；**不得用于真实违规内容**
- **豁免不静默**: 被豁免的行会输出计数（`豁免 N 行（已跳过）`），便于审计
- 豁免是行级的，不会连带放过同一行的其它模式
  （这与占位符白名单不同 —— 白名单是整行过滤，只应用于示例值）

## 作为 git pre-push 钩子

`.git/hooks/pre-push`（记得 `chmod +x`）:

    #!/bin/sh
    repo="$(git rev-parse --show-toplevel)"
    exec "$repo/scripts/prepush-redline-check.sh" "$repo" origin/main

退出码 1 会中止 push。团队协作可用 `git config core.hooksPath <dir>` 统一分发。

钩子里**不要**加 `--worktree`（默认范围已够）: 门禁的职责是「拦住要推上去的内容」，
而 `--worktree` 会把本地未提交的无关改动也算进来，容易造成误阻断。
写文档时就检查属于**开发者的本地习惯**，用 `--worktree` 手动跑 —— 见
[扫描范围（scope）](#扫描范围scope)。

## 自检

    bash scripts/prepush-redline-check.sh --selftest

覆盖通用层样本（正 / 负）、私有层样本（临时 fixture）、分层正确性、豁免用例、
示例模板可解析性、**工作区范围用例**（临时 git 仓库 fixture: 干净 / 未暂存 /
未跟踪 / 已暂存 / 撤销后复跑 / 默认范围隔离 / `--staged`）、**零待扫内容门禁**
（干净检出 ⇒ 退出码 2 且明示 `扫描行数: 0`；有未推送提交且内容干净 ⇒ 退出码 0 且 `N > 0`；
未推送提交内含真红线 ⇒ 退出码 1）。
**改动脚本或词表后先跑自检**，再跑一次真实仓库扫描。

## 判定基准（v3）

红线不是「提到某个词」，而是**该引用能否在仓库内解析**:

- 合法（放过）: 仓库内相对链接、自指通用词
- 非法（命中）: 无法在仓库内解析的外部私有编号 / 版本引用

改 pattern 消除误报时，不要用白名单做「整行免检」—— 那会连带漏掉同行的真红线，
必须改 pattern 本身。

---

## 词表维护纪律

### 新增模式后必须跑一次全量扫描

未推送范围扫描（默认用法）**只能发现新产生的命中**。补全模式后必须对
**已追踪文件 + 全部历史**再扫一遍：

    # 当前工作树（已追踪文件）
    git ls-files -z | xargs -0 grep -lE "<新模式的标签>"

    # main 全历史逐提交
    for c in $(git rev-list main); do git grep -lE "<新模式>" $c 2>/dev/null; done

**原因（实测）**：首次补全「团队名 / 外部系统链接」模式后，一次全量扫描
就在**已推送内容**中发现 36 处此前从未被发现的内部标识——旧词表缺模式
等于**静默漏检**，而不是「没有风险」。

### 私密模式归私有层

团队名 / 实例名 / 租户域名 / 内部系统链接等**本身即敏感**的信息，
只能加进**本地私有词表**（`redline-private.patterns`，已 gitignore）；
只有「任何项目都可能踩的通用坑」才进脚本内置的通用层。

判据：**模式本身泄漏了会不会有害？会 → 私有层。**

### 模式必须特征化，禁止裸通用词

裸词（如单独的「设计文档」）会误伤合法自指表述，产生假阳性；
假阳性会掩盖真阳性。要求「词 + 编号 / 版本 / 路径特征」才算命中。

### 扫描基线

默认范围下，脚本以 `origin/main`（或指定 base-ref）为基线，只扫描**未推送范围**。
基线未更新时（例如刚 fetch 到新历史），结果可能包含已被基线覆盖的提交——
**先 `git fetch` 再扫描**。

`--worktree` / `--staged` **不用**基线；`--all` 同时跑两组（见
[扫描范围（scope）](#扫描范围scope)）。

### 新模式的坑（实测记录）

- 默认范围的「零命中」**不等于**「扫过了」: 未提交改动不在范围内。
  写文档时忘加 `--worktree` → 报零红线而实际根本没扫（本模式的立项原因）。
- 「零命中」还须看**扫描行数**: `扫描行数: 0` = 未检查（退出码 2），不是通过。
  范围选对只解决「扫哪里」；在「已推送到基线 + 工作区干净」的检出上跑 `--all`
  曾报 `RC=0` 而实际扫 0 行 —— **假绿灯**（零待扫内容判据的立项原因）。
- `git diff` **不含 untracked**: 只用 `git diff` 会漏掉新建的文件，
  必须配 `git status --porcelain` 单独读文件内容。
- 行号要按新侧（`+`）计数并让**上下文行也推进**，否则 hunk 里的行号会整体偏移
  （自测用例已锁死这一点）。

---

# terminal 调用分类与度量（scripts/tool_call_audit.py）

设计：[docs/design/terminal-alternatives.md](../docs/design/terminal-alternatives.md)
§二（分类法）/ §六（度量定义）/ §七（M1）。**只读**打开 `audit.db`
（`mode=ro`，无 `-wal` 时用 `immutable=1`：零足迹，不建 `-shm` / `-wal`）。

## 快速开始

    # 默认 7 天窗口 + 默认库 $SHEPHERD_HOME/data/audit.db → Markdown 报告
    python3 scripts/tool_call_audit.py

    # 指定窗口 / 右端 T（Unix 秒或 ISO 时间）
    python3 scripts/tool_call_audit.py --window 30d
    python3 scripts/tool_call_audit.py --window 7d --end 1760000000 --json

    # 全库 + 指定库；flow.db 只用于 approval_requests 护栏（缺失即报缺失，不猜）
    python3 scripts/tool_call_audit.py --db /path/to/audit.db --window all
    python3 scripts/tool_call_audit.py --flow-db /path/to/flow.db

退出码：`0` 报告已出（含空库 / 缺表 / 旧库——报告里写清状态）；
`2` 用法错误 / 库不存在 / 窗口写法不合法（人话报错，不抛 traceback）。

## 口径（与 §二 逐条对应）

- **R1 切段** `&&` / `||` / `;` / 换行；**R2 剥前缀** 环境变量赋值 + 包装词 + 跳过词
  （整段只有跳过词 ⇒ 本段无承重动词）；**R3 首个承重动词**（横幅动词吃掉本段剩余部分、
  `timeout DURATION CMD` 取 `CMD`、块关键字 ⇒ `shellkw`）；**R4 桶映射**（§2.3 的 `bucket`
  闭集，表外 ⇒ `other`）；**R5 双粒度**（命令级桶 + 段级动词直方图分开报）。
- 七个形状信号（§2.4）：`cd_prefix` / `pipe` / `tail_or_err` / `heredoc` / `gt500` /
  `ge5seg` / `simple_readonly`。
- `unparsed`（`params_json` 缺 `command`）**单列报数**；每个百分比都带分母 `(窗口, n)`。
- 两处**校准**（为复现 §2.5 的表而写死，脚本模块文档里有记录）：
  `if` / `elif` 按条件前缀剥掉（取条件里的命令当承重动词）；
  环境变量赋值按文本级正则剥（引号值不含 `$` 时整段算一个赋值，含 `$(…)` 时按空白切词）。

## 指标（§6.3）

`terminal_share`、`bucket_share(b)`、`readonly_direct_rate`
（`(search_files + list_dir + git)` / 该数 + terminal 的 `file_inspect` + `git` 两桶）、
`cd_prefix_share`、`tail_or_err_share`、`simple_readonly_share`；
护栏：`self_guard_events` 的 `decision='approval'` 周计数（audit.db）、
`approval_requests` 的 `action='code.modify'` 周计数（flow.db，缺则报缺失）、
新工具（`git` / `list_dir`）失败率。

> 桶占比**跨实例不可移植**（只有规则可移植）；只比同实例的时间序列。
> 桶是「这条命令主要在干什么」，**不是风险判定**（风险只走 SelfGuard）。
