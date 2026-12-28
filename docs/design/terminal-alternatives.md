# terminal 的分类与替代工具（0.8.0 · #232）

> **一句话**：terminal 占全部工具调用近一半，其中一半是只读的目录/文本检查，再加上 git 读、ad-hoc python 与进程状态；本设计**不改 terminal 的权限**，而是先冻结一套**可复算的分类法**，再只增加**只读**替代工具 —— 新工具 `list_dir`、`search_files` 补齐三个常用参数、新工具 `git`（只读六动作）。写动作、联网 POST、服务重启一律**不进**工具面。
>
> **面向读者**：改工具注册表 / 文件与检索工具 / 工具动作级策略声明 / SelfGuard 与审批接线的贡献者，以及要评估「工具面该不该加一个」的人。
>
> **前置阅读**：[工具系统](tool-system.md)（§3.4 合并与拆分判据 · §5.1 边界必须可见 · §5.2 动作级策略 · §5.3 可见性）、[自我防护与审批](../security/self-guard.md) §4.4（git 写判据）与 §4.5（code-exec 只读证明）、[git 破坏性闸门](../security/git-destructive-gate.md)、[审批与风险分级](approval.md)、[审批作用域](approval-scope.md)（§5.5 与 #170 的关系）。

> 状态：**0.8.0 设计定稿（docs-only）** —— 本文只定规格，不含代码改动、契约改动或迁移；实施拆解见 §七。

> **落地状态（0.8.0 实施）**：**M2 `list_dir` 已落地** —— 新工具 `src/shepherd/tools/list_dir.py`（§4.1 契约 / §8.2 验收），`core/loop.py::_build_registry` 注册，六常量在 `tool_limits.py`，并发分类器 `list_dir_is_concurrency_safe` 在 `concurrency.py`，`TOOL_ICONS["list_dir"] = "📂"`，语言包 `tool.label.list_dir` / `tool.preview.list_dir`（中英），单测 `tests/test_list_dir.py`。**M3 `search_files` 三参数已落地** —— `search_tool.py`：`ignore_case` / `literal` / `context`（§4.2 语义），rg 与 grep 回退两条路径的 argv 映射（grep `-F` 与 `-E` 互斥 ⇒ **替换**匹配器旗标），非法组合**执行前拒绝**，`context` 上限 `SEARCH_CONTEXT_MAX = 5` 登记在 `tool_limits.py`，`context > 0` 的上下文行（`path-line-text` / `--`）走块解析（`_parse_context_blocks`），`concurrency.py::_SEARCH_FILES_KEYS` 同批加三键，单测 `tests/test_search_files_params.py`（§8.3 清单 · 缺省 argv 与输出 golden 对拍；`ignore_case` / `literal` 配 `target='files'` 亦按「不静默忽略」判非法组合）。**M4 只读 `git` 已落地** —— 新工具 `src/shepherd/tools/git_tool.py`（§4.3 契约 / §8.4 验收）：六动作（`status` / `log` / `diff` / `show` / `branch_list` / `rev_parse`，**写动作一律不进**）、固定 argv 前缀（`--no-pager --literal-pathspecs --no-optional-locks -c core.fsmonitor=false -c core.quotepath=false -c diff.external=；diff / show 另带 --no-ext-diff --no-textconv`）、ref / range / path 执行前硬化校验（`--` 分隔）、只读不变量（`--no-optional-locks` + `GIT_OPTIONAL_LOCKS=0`）、六常量为边界登记 `GIT_*`（`tool_limits.py`）、并发分类器 `git_is_concurrency_safe`、`TOOL_ICONS["git"] = "🌿"`、语言包 `tool.label.git` + 六动作 `tool.action.git.*`（中英），单测 `tests/test_git_tool.py`。**M1 分类与度量脚本已落地** —— `scripts/tool_call_audit.py`（只读分类规则 R1–R5 + 七个形状信号，`--window` / `--end` / `--json`），单测 `tests/test_tool_call_audit.py`。**M5（采纳报告）尚未落地。**

---

## 零、结论（TL;DR）

1. **问题不是 terminal 太强，是别的工具够不着**：#232 的 7 天样本（19 会话 / 11,450 次工具调用）里 terminal 5,646 次（**49.3%**）；按首个承重动词分桶，**34.9%** 是文件检查/文本处理、**17.1%** ad-hoc python、**11.6%** git、**6.7%** 进程/服务、**3.5%** http；**57.4%** 以 `cd <dir> &&` 开头。
2. **分类法冻结成五条规则**（§二）：切段 → 剥前缀 → 跳过「跳过词」与**横幅动词** → 取首个承重动词 → 闭集动词→桶；另出七个形状信号。每个数字必须带**窗口与分母**。作废的一个口径：原分类法把 `echo "==="; ls …` 这类命令按 `echo` 归到 shell misc（本机样本 26.6% vs #232 的 8.0%）—— 因为 `echo` 是横幅不是动作 ⇒ 规则 3 必须跳过横幅动词。
3. **复核结论**（§2.4）：本机 `audit.db` 里**没有**那 11,450 行（同一窗口 951 行 / 5 会话；全库 16,027 行 / 122 会话 / 2026-08-16 → 12-19），**绝对数无法复算**，但**比例结构复算得上**：同窗口 terminal 481/951 = **50.6%**；换冻结后的分类法：file_inspect 48.4%、ad-hoc python 11.6%、git 9.1%、sqlite3 CLI 8.7%、shell_scripting 6.2%、process/service 4.2%、http 2.9%。**两套样本都指向同一排序**：文件检查 > python/git > 服务 > 联网。
4. **先做两件、后做一件、明确不做四件**（§三）：
   - **P1** · `search_files` 补三个可选参数：`ignore_case` / `literal` / `context`（**不动工具面**，只补 `-i` / `-F` / `-A|-B` 三个最常用的 grep 开关）；
   - **P1** · 新增 `list_dir`（单动作、只读）—— 工具面 +1；
   - **P2** · 新增 `git`（**只读六动作**：`status` / `log` / `diff` / `show` / `branch_list` / `rev_parse`）—— 工具面 +1；
   - **不做**：git 写动作、`http`、`service`、独立 `grep` 工具；也**不做**「把 terminal 改窄 / 硬拦 `ls`·`grep`·`git`」。
5. **安全边界不扩大**：新工具全部 `risk=read_only` + `summary_turn: true` + `class: read`，**不走 SelfGuard 命令闸门**（没有命令文本、没有写动作 —— 与 `read_file` / `search_files` 同一条路）⇒ 不弹审批卡、不改变任何写通道。git 写判据（推送任何身份一律审批、本地写按 `developer_mode`、销毁档 `deny`）仍**只在** terminal 的命令级闸门里实现一份（§五）。
6. **与 #170 是互补不是替代**：#170 让 terminal 的惯用只读写法被证明为 `read`（少弹卡）；本设计让这些调用**根本不进 terminal**（少调用）。两条都不改对方的判据，也都**不**降低写路径的门槛。
7. **零契约 / 零迁移 / 零配置键 / 零新依赖**：只增 2 个只读工具 + 3 个可选参数。可见面快照会因「**新增可见工具 = 硬失败**」而红 ⇒ 上线卡必须显式重录基线（§6.5）。
8. **度量**（§六）：terminal 占比、只读直通命中率、`ls`/`grep`/`git` 承重动词计数、`cd … &&` 占比、`| tail` / `2>&1` 占比；护栏 = 审批卡**不上升** + 无新增拒绝类别。**M1 先落 `scripts/tool_call_audit.py`** —— 没有同一份可复算脚本，这些数字下个月又只剩转述。

---

## 一、问题（#232 现状与量测）

### 1.1 现状：terminal 是兜底

#232 正文给出 7 天（19 会话）的调用分布：terminal **5,646**（49.3%）、read_file 1,607（14.0%）、search_files 1,369（12.0%）、db_query 1,116（9.7%）、patch 636（5.6%）、write_file 316（2.8%）、process 111（1.0%）。terminal 是第二名 read_file 的 **3.5 倍**，排名不是「偶尔用」，而是**主通道**。

对 5,632 条 terminal 命令的分类（#232 口径）：文件检查/文本处理 1,967（34.9%；grep 838 · ls 748 · sed 159 · find 40）、ad-hoc python 965（17.1%）、shell 构造 750（13.3%）、git 628（11.6%；**只读 472** / 写 132）、shell misc 452（8.0%）、进程/服务 377（6.7%；systemctl 205 · journalctl 128）、http 199（3.5%）、fs mutate 157（2.8%）、build/test 93（1.7%）、shepherd CLI 36（0.6%）、sqlite3 8（0.1%）。

形状信号：**57.4%** 以 `cd <dir> &&` 开头；**23.9%** 带 `| tail` 或 `2>&1`；10.1% 用 heredoc；12.1% 超过 500 字符；43% 有 ≥5 个段；grep 出现在 1,765 条命令里（844 条承重 + 675 条在管道后做过滤）；ls 出现在 1,318 条里（748 条承重）；**696 条（12.3%）是纯只读的文件检查管道**（≤2 段、全是读动词）。

### 1.2 复核（本机 `audit.db` 读数）

数据源：`$SHEPHERD_HOME/data/audit.db` → `tool_audit`（列：`session_id` / `tool_name` / `params_json` / `created_at`），只读打开。两个样本：**全库**与**#232 同窗口**（2026-12-12 10:46 → 2026-12-19 10:46，UTC+8）。

| 口径 | 全库 | #232 同窗口 | #232 正文 |
|---|---:|---:|---:|
| 调用数 | 16,027 | 951 | 11,450 |
| 会话数 | 122 | 5 | 19 |
| 时间范围 | 2026-08-16 → 12-19 | 12-13 → 12-17 | 12-12 → 12-19 |
| terminal | 4,624（28.9%） | **481（50.6%）** | 5,646（49.3%） |
| db_query | 4,495（28.0%） | 171（18.0%） | 1,116（9.7%） |
| search_files | 2,367（14.8%） | 105（11.0%） | 1,369（12.0%） |
| read_file | 1,900（11.9%） | 90（9.5%） | 1,607（14.0%） |

**结论（如实）**：

- **绝对数复算不出来** —— 本机 `audit.db` 同窗口只有 951 行 / 5 会话；全库最大的单会话 948 行、最大的单日 932 行。11,450 行 / 19 会话的样本不在这个文件里（该样本来自上报实例；本地库不保留 / 不包含它）。
- **比例结构复算得上** —— 同窗口 terminal 恰好在 50% 上下（50.6% vs 49.3%）；排序一致；`cd … &&` 58.0% vs 57.4%，`| tail`·`2>&1` 25.8% vs 23.9%，≥5 段 50.9% vs 43%，heredoc 2.3% vs 10.1%。
- **样本不是同一台机器的全部工作形状** —— 本机窗口里 `sqlite3` CLI 读外部库 42 条（8.7%）远高于 #232 的 0.1%，因为本地那几天的主线是排查一个外部服务的库。**桶占比不能跨实例搬家**（只有分类法可以）。
- 所以：**#232 的数字当作主样本**，本机读数当作「方法能在第二份数据上复现」的旁证；§6 的基线一律以 M1 脚本在**发布前一周**的输出为准。

### 1.3 根因（五条）

1. **没有「列目录」这个名词** —— 目录清单没有对应工具；`search_files(target='files')` 是**按名字搜**（无深度、无大小/时间、无 plain 排序），模型要 `ls -la … | head` 时找不到别的出口。
2. **内容搜索的名字与参数都不像 grep** —— `search_files` 已支持 `content`（带行号）/ `files_only` / `count`，也已接受单文件 `path`（#308 已修），但缺三个最常用的开关（`-i` / `-F` / `-A|-B`）；模型看到 `grep -rn` / `grep -i` 时想不起它（12% 的调用给了它，仍没挤掉 grep）。
3. **没有 git 工具** —— 628 条（11.6%）全要 `cd <repo> && git …`；读动作（status/log/diff/show/rev-parse/branch）天然只读，却只能借 terminal。
4. **找数据的另一条路是 sqlite3 / ad-hoc python** —— **本设计不处理**：`db_query` 的裸名白名单、#282 的引导（已修）与 #170/#213 的只读证明各自负责。
5. **输出形态** —— 工具返回的文本经常还要模型自己削（`| tail` / `2>&1` 25.8%）：边界对模型不可见（[工具系统](tool-system.md) §5.1）。新工具必须把条数/字节上限**写进 schema 与说明**。

### 1.4 影响面

- 上下文成本：一条 `cd … && grep … | head -20` 的命令文本 + 原始输出 + 过滤开销都进消息。
- 审批成本：terminal 里命中保护目录的只读形态会进 P0 卡（#170 的量测：9 张卡 8 张是纯读）。
- 可审计性：同一类查询有 N 种写法，`tool_audit` 只能按字符串归类；结构化工具能给闭集参数。

---

## 二、分类法（冻结口径 · 可复算）

> 目标：**同一份 `audit.db`，任何人按本节实现都得到同一个分布**。规则以「闭集 + 明确的跳过表」表述，不用启发式打分。

### 2.1 数据源与窗口

- 表：`tool_audit`（只读打开，`mode=ro`）；取 `tool_name` / `params_json` / `created_at` / `session_id`。
- 窗口：`[T − 7 天, T)`，`created_at` 是 Unix 秒；报告必须写明 `T`、时区、行数、去重 `session_id` 数。
- terminal 命令：`json.loads(params_json)["command"]`；解析失败行计入 `unparsed`（**必须报数**，不得静默丢）。
- 报告里每个百分比都带分母：`(窗口, n)`。

### 2.2 五条规则

**R1 切段** —— 按 `&&`、`||`、`;`、换行 切成段（不做完整 shell 语法分析，见 §2.5 盲区）。

**R2 剥前缀** —— 对每一段，从左依次剥掉：环境变量赋值（`^[A-Za-z_][A-Za-z0-9_]*=`）、包装词（`sudo` `env` `time` `command` `exec` `nohup` `nice` `ionice` `stdbuf` `then` `do` `!`）、跳过词（`cd` `pushd` `popd` `export` `set` `unset` `shopt` `alias` `umask` `true` `:`）。

**R3 取首个承重动词** —— 跳过**横幅动词**（`echo` `printf` `date` `sleep` `false` `pwd` —— 它们只是分隔线或等待，不决定这条命令在干什么），取剩下的第一个词作为**承重动词**（`os.path.basename(token.strip("'\"()"))`）。

- 段的头是 shell 关键字（`for` / `if` / `while` / `until` / `case` / `select` / `function` / `{` / `(`）⇒ 承重动词记 `shellkw`；
- `timeout DURATION CMD …` ⇒ 承重动词取 `CMD` 的 basename（`timeout` 自己不算）；
- 一整条命令**只有**横幅/跳过词 ⇒ `banner_only`。

**R4 桶映射** —— 承重动词按**闭集表**落到一个桶（表见 §2.3）；表里没有的动词 ⇒ `other`（不得按「看起来像读」猜）。

**R5 双粒度** —— 每条命令只归属**一个**桶（R3 的承重动词）；另外统计**全部段**的动词直方图（用于量「管道后的过滤动词」，例如 `| grep`），两者不混算。

### 2.3 桶定义与动词闭集

| 桶 | 动词闭集（承重动词命中即归本桶） |
|---|---|
| `file_inspect` | `ls ll la dir tree grep egrep fgrep rg ag ack cat head tail less more wc find fd stat file du df sed awk nl column diff cmp jq cut sort uniq tr strings basename dirname realpath readlink md5sum sha256sum sha1sum xxd od tac rev paste comm join fold fmt pr expand unexpand iconv base64` |
| `python` | `python*`（`python` / `python3` / `python3.N`）；再按 `-c` / `-m` / heredoc / 脚本 二分 |
| `git` | `git`；另出子命令直方图（读/写分档见 §2.4 脚注） |
| `process_service` | `systemctl journalctl service ps pgrep pkill kill killall top htop lsof ss netstat supervisorctl loginctl dmesg free uptime vmstat iostat docker podman tmux screen pm2` |
| `http` | `curl wget http https fetch` |
| `fs_mutate` | `mkdir rmdir cp mv rm touch ln chmod chown chgrp install rsync truncate mktemp dd tar unzip zip gzip xz tee patch` |
| `build_test` | `node npm npx yarn pnpm make cmake cargo go uv pip pip3 poetry pytest jest vitest tsc esbuild vite webpack ruff eslint prettier mypy black gradle mvn` |
| `sqlite3_cli` | `sqlite3` |
| `shepherd_cli` | `shepherd hermes lark-cli flute mumu` |
| `shell_misc` | `which whereis type test [ [[ exit read source . eval seq yes hostname whoami id uname env printenv locale tput clear history wait jobs shift return watch xargs sh bash` |
| `shell_scripting` | 承重动词为 `shellkw`（R3） |
| `other` | 以上都不是 |
| `banner_only` | R3 只有横幅/跳过词 |

### 2.4 形状信号（七个，逐个写死判据）

| 信号 | 判据 |
|---|---|
| `cd_prefix` | `^\s*(cd|pushd)\s+.*&&`（跨行） |
| `pipe` | 命令文本含 `|` |
| `tail_or_err` | `\|\s*tail\b` 或 `2>&1` |
| `heredoc` | 含 `<<` |
| `gt500` | `len(command) > 500` |
| `ge5seg` | R1 段数 ≥ 5 |
| `simple_readonly` | 段数 ≤ 2，每段承重动词 ∈ `file_inspect ∪ {cd, head, tail, sort, wc, xargs, cut, tr, uniq, grep, rg}`，且无 `>` 重定向（`2>&1` 除外） |

### 2.5 复核结果（冻结口径下的两个样本）

`file_inspect` 在换用「跳过横幅动词」后成为第一桶，两个样本都是：

| 桶 | #232 同窗口（n=481） | 全库（n=4,624） |
|---|---:|---:|
| file_inspect | 233（48.4%） | 2,316（50.1%） |
| python | 56（11.6%） | 463（10.0%） |
| git | 44（9.1%） | 357（7.7%） |
| sqlite3_cli | 42（8.7%） | 344（7.4%） |
| shell_scripting | 30（6.2%） | 249（5.4%） |
| process_service | 20（4.2%） | 420（9.1%） |
| http | 14（2.9%） | 56（1.2%） |
| shell_misc / other / fs_mutate / build_test / shepherd_cli / banner_only | 18 / 18 / 2 / 4 / 0 / 0 | 108 / 117 / 85 / 24 / 64 / 21 |

窗口内的承重动词前十二：`grep 80 · ls 73 · git 44 · sqlite3 42 · python 32 · shellkw 30 · sed 29 · python3 24 · find 21 · curl 14 · bash 12`.

细节（决定契约的参数面）：窗口内 grep 出现在 191 条命令里，其中 80 条是承重动词 ⇒ 其余约 111 条是管道里的过滤段；开关分布 `-n 56 · -E 54 · -rn 36 · -i 26 · -iE 22 · -v 21 · -c 13 · -oE 10`。ls 出现在 100 条命令里（73 条承重），开关 `-la 64 · -d 15 · -1 14 · -l 6`。sqlite3 出现 72 条，其中 69 条带只读证据（`-readonly` / `mode=ro` / `.tables` / `.schema` / `SELECT`）—— 归 `db_query` 的事，本设计不碰。

> **脚注（git 读/写）**：#232 样本里 git 628 条中只读 472 / 写 132。本机样本的 git 子命令里 `log` / `status` / `diff` / `branch` / `ls-files` / `show` 明显多于写子命令（`add` / `commit` / `worktree`）—— 写子命令占比逐实例波动，只用读/写二分，不逐项复算。

### 2.6 分类法的已知盲区（必须写在报告里）

- 不做完整 shell 解析：`$(...)`、`bash -c '…'`、`xargs …` 里面的动词不在 R3 的视野里（落到 `shell_misc` / `other`）。
- 首段承重：`cd dir && grep … && sed -i …` 只归 `file_inspect`（写段不改变桶）—— 所以桶是「这条命令主要在干什么」，不是风险判定；**风险判定只走 SelfGuard**，不读这张表。
- 重定向写（`> file`）不改变桶。
- 桶占比跨实例不可移植（§1.2 已证），只有规则可移植。
- `unparsed`（`params_json` 缺 `command`）必须单列；当前两个样本都是 0。

---

## 三、工具面决策（先做 / 不做）

### 3.1 判据（照抄本仓既有纪律，不新造）

- [工具系统](tool-system.md) §3.4 的五条拆分/合并判据（风险是否同档 → 白名单是否需要不同 → 参数集重叠是否 < 一半 → 同一对象 / 同风险 / ≤8 动作 → 能否一句话说清）。
- `AGENTS.md` 的足迹阶梯：能扩展现有代码就不加新模块；**新核心工具**只在能力基本且不可替代时加。
- 结论不是「越多越好，也不是越少越好」：**先做「只读且高频」，不做「写或有副作用」**。

### 3.2 决策表

| 候选 | 决定 | 优先级 | 覆盖（#232 / 本机窗口） | 理由 |
|---|---|---:|---|---|
| `search_files` 补 `ignore_case` / `literal` / `context` | **做** | P1 | grep 承重 844（15.0%）/ 80（16.6%）+ 管道过滤 | 扩展既有工具，零新工具面；开关直接来自实测习惯 |
| `list_dir` 新工具（单动作只读） | **做** | P1 | ls 承重 748（13.3%）/ 73（15.2%） | 目录清单没有名词可用；参数集与 `search_files` 重叠 < 一半 |
| `git` 新工具（**只读六动作**） | **做** | P2 | git 只读 472（8.4%）/ ~44（9.1%） | 读动作天然只读、无审批；写动作**不进**工具（§五） |
| git 写动作（add / commit / push / worktree） | **不做** | — | 132（2.3%） | 写判据只保留一份（terminal + SelfGuard） |
| `http` 工具（带 header / POST） | **不做** | — | 199（3.5%）/ 14（2.9%） | 新出站能力类，须单独定 SSRF / 凭据 / 审批口径；`web_search` 已覆盖无 header 的 GET |
| `service` 工具（systemctl / journalctl） | **不做** | — | 377（6.7%）/ 20（4.2%） | 主机级、跨 profile 的同一 OS 用户；重启必须留审批；日志有体积与凭据 |
| 独立 `grep` 工具 | **不做** | — | — | 与 `search_files` 重叠 ⇒ 两个内容搜索工具必然漂移 |
| 把 terminal 改窄（硬拦 `ls`/`grep`/`git`） | **不做** | — | — | 会伤真实工作流；杠杆在「有更好的工具」+ 提示，不在拦 |
| ad-hoc python / sqlite3 读 | **不做** | — | 965（17.1%）/ 56（11.6%） | 归 #170（只读证明）、#213（作用域）、`db_query` 白名单与 #282（引导） |

### 3.3 覆盖率上限（不是承诺）

按承重动词算，#232 样本里 P1 + P2 直接对着的命令：grep 844 + ls 748 + git 读 472 = 2,064 / 5,632 = **36.6%**；本机窗口：80 + 73 + 44 = 197 / 481 = **41.0%**。再算上 `find` / `sed` / `cat` 的一部分可被 `list_dir` / `search_files` 分担，理论天花板约 40–45%。**采纳率**才是指标（§六），天花板只用来排优先级。

### 3.4 为什么 `list_dir` 不并进 `search_files`（逐条对判据）

1. **风险同档**（都 `read_only`）⇒ 判据 1 *不反对* 合并。
2. **白名单不需要不同** ⇒ 判据 2 不反对。
3. **参数集重叠 < 一半** ⇒ 判据 3 **反对合并**：`search_files` 的必填是 `pattern`（目录清单没有 pattern），另外 8 个参数里只有 `path` / `limit` 两个能复用；`depth` / `sort` / `kind` / `show_hidden` 在内容搜索里无意义。
4. 合并需要把 `pattern` 变可选 + 给 `target` 加第三个枚举值 —— 等于在「搜索」的 schema 里塞一个**不搜索**的模式，模型更难传对。
5. **一句话**：`list_dir` 是「看目录里有什么」，`search_files` 是「按条件找东西」—— 判据 5 说得出两句不同的话 ⇒ 拆。

---

## 四、工具契约

> 三个改动共享同一套纪律：**声明与 schema 同处**（`tool_policy.declare`，[工具系统](tool-system.md) §5.2）、**边界登记在 `tool_limits.py`**（§5.1）、**动作文案与图标同批登记**、**并发安全分类器同步**（[工具调用并发调度](tool-call-scheduling.md)）。

### 4.1 `list_dir`（新 · 单动作 · 只读）

**声明**：`declare(tool="list_dir", sole={"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ})`。
**说明（description）**：首句写明替代对象 —— `Use this instead of ls / ls -la / find in terminal.`；后附中英对照与上限（`limit`、深度上限、被剪枝的目录）。

#### 4.1.1 参数

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `path` | string | 省略 ⇒ 当前 Project 主路径（未绑定 ⇒ 进程 cwd） | 目录；支持 `@别名/子路径`；**统一走 `flow.project_context.resolve_paths(tool="list_dir", multiple=False)`**（与 `read_file` / `search_files` 同一入口：越界照常列 + 结果标注 + 审计，不硬拒） |
| `depth` | integer 0–3 | 1 | 0 = 只列 `path` 自身一层；1 = 再列直接子目录一层；依此类推。超 3 明确拒绝（不静默截断） |
| `kind` | enum `all`·`files`·`dirs` | `all` | 过滤条目类型 |
| `sort` | enum `name`·`mtime`·`size` | `name` | `name` = 字节序升序；`mtime` / `size` = 新 / 大在前；排序在所有条目取回后做（稳定，分页可复现） |
| `limit` | integer 1–500 | 200 | 最多返回条目；**超过上限明确拒绝**（§5.1 规则 2：不静默截断） |
| `show_hidden` | boolean | false | 是否列出点开头条目；`.git` / `node_modules` / `venv` / `site-packages` 等**重目录**默认剪枝，规则与 `search_files` 的 `_relaxed_filters` 同源（把 `path` 指到剪枝目录内部时自动放宽） |

#### 4.1.2 输出（有界 · 可判别）

第一行是头：显示路径（相对化）、`depth`、`sort`、目录/文件计数、「是否截断」；其后每行一条：`<t|d|l> <size|-> <mtime> <name>`（`l` = 符号链接，**不跟随**，`os.stat(..., follow_symlinks=False)`）；目录名带 `/`。末尾在截断时说明「showing N of M」并给下一步（加 `limit` / 缩 `depth` / 缩 `path`）。

#### 4.1.3 边界（登记在 `src/shepherd/tools/tool_limits.py`，一处登记别处引用）

| 常量 | 默认 | 可调出口 |
|---|---|---|
| `LIST_DIR_DEFAULT_LIMIT` | 200 | 工具参数 `limit` 默认值 |
| `LIST_DIR_MAX_LIMIT` | 500 | 工具参数 `limit` 上限（超限拒绝） |
| `LIST_DIR_MAX_DEPTH` | 3 | 工具参数 `depth` 上限（超限拒绝） |
| `LIST_DIR_MAX_OUTPUT_BYTES` | 50,000 | 代码常量（与 `SEARCH_MAX_OUTPUT_BYTES` 同量级） |
| `LIST_DIR_MAX_VISIT` | 20,000 | 遍历访问上限（防深树拖死） |
| `LIST_DIR_TIMEOUT` | 5 s | 墙钟预算（`asyncio.to_thread` 里跑 + deadline 检查） |

#### 4.1.4 与 terminal 的边界

- **不做** shell 展开（无通配符 / 花括号 / 变量 / 管道）；不做内容读取；不做递归写；不跟随符号链接；不做 `du` 式递归大小汇总（只报 `stat` 大小，目录记 `-`）。
- `path` 是**文件**不是目录 ⇒ `Error: not a directory …` + 指路 `read_file(path=…)`；`path` 不存在 ⇒ `Error: no such directory …` + 指路 `list_dir(path=父目录)` 或 `search_files(target="files", pattern=…)`。
- 列出 `.db` / 二进制不返回内容（只给名字与大小）。
- 权限不足：报 `Error: permission denied: <path>`（照常记失败，不抛栈）。
- **反例不替代 `terminal`**：要跑 `find -exec` / `xargs grep` / `awk` 聚合 → 仍是 terminal（并受 SelfGuard）。

#### 4.1.5 文案 / 图标 / 并发 / 注册

- 图标：`TOOL_ICONS["list_dir"] = "📂"`（📂 尚未占用；📁 已属 `project_list`、🗂️ 已属 `story_archive` / `workspace`，不共用）；无动作级图标（单动作 ⇒ 用工具图标，[工具系统](tool-system.md) §5.2 图标口径）。
- 语言包（`locales/zh.yaml` + `locales/en.yaml` 同批）：`tool.label.list_dir`（zh「列目录」/ en `list dir`）、`tool.preview.list_dir`（`{path}`）。
- 并发：`concurrency.py` 新增 `list_dir_is_concurrency_safe(args)`（纯只读 + 参数形状合法 ⇒ True；未知键 ⇒ False 回落独占）。
- 注册：`src/shepherd/core/loop.py::_build_registry` 加一行，并在同批把声明带进注册表（防漂移守卫 `tool_policy.report_drift` 会查两个方向）。

### 4.2 `search_files` 三个参数（不动工具面）

现状（不动）：`pattern` / `path` / `target`（content·files）/ `file_glob` / `output_mode`（content·files_only·count）/ `limit` / `offset` / `timeout`；已有行号、单文件 `path`、50 KB 总输出上限（`SEARCH_MAX_OUTPUT_BYTES`）与 2000 字符/行。

| 新参数 | 类型 | 默认 | 语义 | rg / grep 映射 |
|---|---|---|---|---|
| `ignore_case` | boolean | false | 忽略大小写 | rg `--ignore-case` / grep `-i` |
| `literal` | boolean | false | 字面量（不按正则解析） | rg `--fixed-strings` / grep `-F` |
| `context` | integer 0–5 | 0 | 匹配行前后各 N 行（仅 `target="content"` 且 `output_mode="content"` 时合法） | rg `-C n` / grep `-C n` |

纪律：

- **默认全不变**：三个参数都不给时，构造出的 argv 与输出**逐字节一致**（回归测试钉住）—— 这是「只加不改」的最低要求。
- 非法组合**明确拒绝**（执行前）：`context > 0` 而 `target="files"` 或 `output_mode != "content"` ⇒ 一条说明文案，不静默忽略。
- 并发分类器的 `_SEARCH_FILES_KEYS` 同批加三个键（否则新参数一用就被判「未知键」⇒ 退回独占，只是变慢，但属于本应该一起改对的）。
- 说明（description）里加一句：`Use this instead of grep / grep -rn / grep -i / grep -F / grep -C in terminal.` 并逐参数标出对应开关。
- **不做**：`-v` 反选、`-o` 仅匹配、非对称 `-A`/`-B`、`--multiline`、JSON 输出、`awk`/`sed` 式变换 —— 需要这些就是「批量加工」，不是「读查询」。

### 4.3 `git`（新 · 只读六动作）

**声明**：`declare(tool="git", actions={...六个动作全部 {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ}})`。
**说明（description）**：首句 `Read-only git inspection. Use this instead of cd <repo> && git status|log|diff|show|rev-parse|branch in terminal.` 并逐动作一句话（合并工具的硬要求，[工具系统](tool-system.md) §3.4）；末尾写明「写动作不在本工具内，用 terminal（走 SelfGuard git 闸门）」。

#### 4.3.1 动作面（6 个，≤8）

| action | 参数 | 默认 | 输出要点 |
|---|---|---|---|
| `status` | `short` bool、`path` string? | `short=true`（`--short --branch`） | 分支 + 变更清单；`short=false` 给普通长格式 |
| `log` | `limit` 1–200、`ref`?、`path`?、`stat` bool | `limit=20`、`stat=false` | 每行 `--date=short --format=%h %ad %an %s`；`stat=true` 附 `--stat` |
| `diff` | `staged` bool、`range`?、`path`?、`stat` bool、`context` 0–10 | `staged=false`、`context=3` | 工作树 vs 索引（`staged=true` ⇒ `--cached`）；`range` 形如 `A..B` / `A...B` |
| `show` | `ref`（默认 `HEAD`）、`stat` bool、`path`? | — | 提交对象；`path` 限定该路径的 diff |
| `branch_list` | `all` bool、`verbose` bool | `false` | `-a` 含远端；`-v` 带上游/领先落后 |
| `rev_parse` | `ref`（默认 `HEAD`）、`short` bool | `short=false` | 解析出的 SHA（`short=true` ⇒ `--short`） |

公共参数：`action`（必填，enum 六值）、`repo`（可选；省略 ⇒ 当前 Project 主路径 / 进程 cwd；`@别名` 可用；**统一走 `project_context.resolve_paths(tool="git", multiple=False)`**）。

#### 4.3.2 边界（登记在 `tool_limits.py`）

| 常量 | 默认 | 说明 |
|---|---|---|
| `GIT_TIMEOUT_DEFAULT` / `GIT_TIMEOUT_MAX` | 15 s / 60 s | 子进程超时；超限明确拒绝（同 terminal §5.1 规则 2） |
| `GIT_MAX_OUTPUT_BYTES` | 50,000 | 输出硬上限，截断保头 + 尾标 |
| `GIT_LOG_DEFAULT_LIMIT` / `GIT_LOG_MAX_LIMIT` | 20 / 200 | `log` 条数（超上限拒绝） |
| `GIT_DIFF_CONTEXT_MAX` | 10 | `diff` 的 `-U` 上限 |

输出：首行 `repo: <display> · git <action> …`；非零退出 ⇒ `Error: git <action> failed (exit N): <stderr 尾>`（首行以 `Error` 开头 ⇒ `registry.detect_failure_text` 记失败，见 [工具系统](tool-system.md) §4.3）；超时 ⇒ `Error: git timed out after Ns`；`git` 不存在 ⇒ `Error: git is not installed`。

#### 4.3.3 参数面与硬化（不能靠「反正好人」）

- **无 shell**：`asyncio.create_subprocess_exec`（argv 数组），不拼字符串。
- **固定 argv 前缀**（不暴露给模型）：`--no-pager`、`--literal-pathspecs`（路径按字面量，禁 `:(glob)` 魔法）、`--no-optional-locks`、`-c core.fsmonitor=false`、`-c core.quotepath=false`、`-c diff.external=`、`--no-ext-diff`、`--no-textconv`（diff / show）。
- **环境**：`GIT_OPTIONAL_LOCKS=0`、`GIT_TERMINAL_PROMPT=0`、`GIT_PAGER=cat`、`PAGER=cat`、`GIT_EXTERNAL_DIFF=`、`LC_ALL=C.UTF-8`（文件名仍 UTF-8；`quotepath=false` 防转义）。
- **ref / range 校验**（唯一的外部字符串入口）：`^[A-Za-z0-9._/@^{}~:+-]{1,200}$` 且**不以 `-` 开头**；`path`：不含 NUL / 换行，不以 `-` 开头，≤ 500 字符，**一律放在 `--` 之后**。
- **只读不变量**（测试钉住）：调用前后比较 `git status --porcelain` 与仓库内文件 mtime/内容不变；`--no-optional-locks` 保证 `status` 不去抢 index 锁、不写 index。
- **为什么禁 `core.fsmonitor` / 外部 diff**：仓库自己的 `.git/config` 可以把 `core.fsmonitor` 指到一个可执行文件 ⇒ 一次「只读」的 `git status` 就能跑代码。terminal 的 `git status` 今天就有这个暴露面；本工具的 argv 前缀把它**关掉**（比 terminal 更窄，不是更宽）。

#### 4.3.4 被排除的动作（写动作一律不进）

`add` / `commit` / `push` / `pull` / `fetch` / `checkout` / `switch` / `reset` / `rebase` / `merge` / `stash` / `worktree` / `apply` / `clean` / `restore` / `rm` / `mv` / `tag` / `config` / `remote`（写形态）…… 全部**不暴露**。

- 写判据现在**只有一份实现**：`src/shepherd/security/self_guard.py` 的 `_git_push_gate`（推送任何身份一律审批）、`_git_local_write_guard`（本地写按 `developer_mode`）、`_git_destructive_hit`（丢弃/销毁档 `deny`，见 [git 破坏性闸门](../security/git-destructive-gate.md)）。
- 如果以后要加 git 写动作，**必须**复用这几个函数并进审批通道，不许重写判据；那是一个独立设计，不在本文范围（§十）。

#### 4.3.5 其他接线

- 图标：`TOOL_ICONS["git"] = "🌿"`（🌿 空闲）；动作级图标不登记（六动作都不是「查看类」特例的必需覆盖 —— 若状态播报需要，按 [工具系统](tool-system.md) §5.2 图标口径只允许复用查看 👀 / 列表 📋）。
- 语言包：`tool.label.git`（zh「版本库」/ en `git`）+ 六个动作的 `tool.action.*` 文案（逐动作一句，同批中英登记）。
- 并发：`git_is_concurrency_safe(args)`（只读 + 参数合法 ⇒ True；`repo` 不存在也先判 False 回落独占）。

### 4.4 明确不做的工具（含理由，见 §三）

- `git` 写动作 —— 写判据只留一份（terminal + SelfGuard）。
- `http` —— 新出站类；要定 header / 凭据 / 目标白名单 / 审批，单独设计。
- `service` —— 主机级共享 OS 用户；查询（`--user`）虽然只读，但「重启」必须审批，做成工具会把审批半径与观测面一起放大。
- 独立 `grep` / `search` —— 与 `search_files` 重叠。
- `shell` 包装类工具（类似 `run` / `exec`）—— 就是 terminal 换个名字，不解决任何事。

---

## 五、安全与审批交互（与 #170 的关系）

### 5.1 三张闸门的分工（别混）

| 闸门 | 判什么 | 在哪 | 本次改动 |
|---|---|---|---|
| 动作级策略（`tools/tool_policy.py`） | **工具 × 动作**：`allow / deny / approval` 三态 + 风险档 + 汇总回合可见性 | 注册表 / 审批引擎 / 播报 / 审计 | 新工具逐动作声明 `read_only`；**无新审批档** |
| SelfGuard 命令闸门（`security/self_guard.py::check_command`） | **terminal 的命令文本**：自服务 / 自进程 / 机器级 / 自我修改 / git 写 / code-exec 只读证明（§4.5 与 #170） | `tools/terminal.py` 调用 | **一字不改** |
| 审批引擎（`approval/`） | 要人点头的请求（P0/P1/P2 + #213 作用域） | 只有命中前两层才会来 | **一字不改** |

### 5.2 新工具不改变任何判据

- 新工具**没有命令文本、没有写动作** ⇒ 不调 `check_command`（`read_file` / `search_files` / `db_query` 今天就是这样：读工具不进命令闸门）。
- **不新建权限类**：`list_dir` 能看到的，今天 `read_file`（读任意文件）+ `search_files`（rg 扫任意目录）已经能拿到；`git` 只读能看到的，今天 `terminal` + `git` 也已经能拿到。新增的是**可发现性与结构化**，不是能力面。
- 所有新动作 `risk=read_only` ⇒ 审批引擎按既有一档「只读：无副作用，直接执行」；`tool_audit` / `ToolCallRecord` 照常留痕（成功 / 失败语义按 [工具系统](tool-system.md) §4.3）。

### 5.3 与 #170 的关系（互补方向）

- **#170**（已修/待修的部分）：让 terminal 的惯用只读写法被证明为 `read`（`cd … && python3 -c …`、`… 2>&1 | tail`、`with sqlite3.connect(...)` 等）⇒ 直接 `allow`，不弹卡。
- **本文**：让 `ls` / `grep` / `git` 读这类调用**根本不进 terminal** ⇒ 不生成命令文本，也就不用走证明。
- 两条**不重叠、不互相替代**：证明不了也没关系（因为不进 terminal）；进了 terminal 的命令照旧要过证明。#170 改的是 `_code_exec_single_unit` / `_classify_code_exec_detail`；本文不改它们，也不改 `_code_exec_read_pass_result`。
- 与 #213（审批作用域）的关系同 [审批作用域](approval-scope.md) §5.5：证明优先于「记住」，结构化工具优先于「记住」—— 都是把弹卡集合做小。
- **棘轮方向**：若这批工具把 terminal 里只读文件检查的占比压下去，**#170 的收益会相应变小**（那是好结果，不是被架空）。

### 5.4 `git` 只读工具不会绕过 git 闸门（逐条）

1. **没有写动作可调**：schema 的 `action` enum 只有六个只读值；registry 对枚举外的值直接拒（不是靠模型自觉）。
2. **不接受任意 git 选项**：模型只能填 `action` / `repo` / 已列参数；`--git-dir` / `-c` / `--output` / `--ext-diff` 这类全局选项不暴露。
3. **ref / path 校验 + `--` 分隔**：`ref="--output=/tmp/x"` 之类以 `-` 开头 ⇒ 执行前拒；argv 不含 shell。
4. **仓库自带的执行钩子被关掉**：`core.fsmonitor=false`、`--no-ext-diff`、`--no-textconv`、`diff.external=`（见 §4.3.3）。
5. **只读不变量有测试**：调用前后仓库状态与文件不变（含 mtime / 内容摘要）。
6. **写路径只能是 terminal** ⇒ 仍走 `check_command` 的 git 三层判据：`_git_destructive_hit`（`deny`）→ `_git_push_gate`（无论身份，审批）→ `_git_local_write_guard`（按 `developer_mode`）。**不新增入口**（没有「用 git 工具绕过 push 审批」这种形状）。

### 5.5 保护目录（例如 `$SHEPHERD_HOME/data`、`souls/`、`src/`）

- 读：新工具读到的与 `read_file` / `search_files` 今天读到的**同一批东西**；只读不受 protect 档限制（既有口径）。
- 写：新工具**不能写** ⇒ `souls/`、`src/`、数据目录写保护一字不动。
- 唯一要说的：**`git status` / `diff` / `show` 在 `src/` 上读不出「改动」以外的副作用**（`--no-optional-locks`）；要改 `src/` 仍是 terminal 的 `git add` / `commit` 或 `write_file` / `patch`（各自的闸门不变）。

### 5.6 fail-closed 清单

| 情形 | 行为 |
|---|---|
| 未声明的动作 / 拼错的参数名 | registry 拒（`unknown parameter` / 三态 `deny`，[工具系统](tool-system.md) §5.2）；不抛出栈 |
| `limit` / `depth` / `context` 超上限 | **执行前明确拒绝**并给可用上限（不静默截断） |
| `context > 0` 但与 `target`/`output_mode` 不匹配 | 明确拒绝 + 一句「只在 content 模式下可用」 |
| `path` 不存在 / 是文件 / 无权限 | `Error: …` + 下一步提示（记失败，不改成功） |
| `repo` 不是 git 仓库 | `Error: git status failed (exit 128): fatal: not a git repository …` |
| 子进程超时 | `Error: git timed out after Ns`（只读命令无副作用；不重试） |
| `git` 可执行缺失 | `Error: git is not installed` |
| 输出超上限 | 截断 + 尾标说明字节上限（`GIT_MAX_OUTPUT_BYTES` / `LIST_DIR_MAX_OUTPUT_BYTES`） |
| 未知工具名 | 既有 `unknown_tool_message`（列出已注册工具） |

---

## 六、迁移、采纳与成功度量

### 6.1 迁移：没有数据与契约要迁

纯加工具 / 加可选参数：**无迁移号、无配置键、无 HTTP 操作数变更、无新依赖**。老 profile 不改一行配置也能用（默认可见，因为动作含 `read_only`，[工具系统](tool-system.md) §5.3）。

### 6.2 采纳 = 可发现性（description 是第一杠杆）

- 三个工具的 `description` **首句就写替代对象**（`Use this instead of … in terminal`），并逐参数给出对应开关（`grep -i` ↔ `ignore_case` …）。
- `terminal` 的软提示（`_soft_prompt` 的 `_SOFT_PROMPTS["read"]`）后续可选加一句指路 `list_dir` / `git`；**只加提示，不加拦截**（本设计不新增任何 terminal 阻断）。
- 技能层（L2 / L3）里凡写「`ls …` / `grep …` / `git log …`」的段落，由维护者按同一通道改指到新工具 —— 属运行层治理，不随本仓库发行（本仓库只提供引擎内置技能同步，见 M2–M4）。

### 6.3 度量定义（全部从 `audit.db` 一个文件出数，M1 脚本负责）

- `terminal_share` = `tool_audit` 里 `tool_name='terminal'` 行数 / 窗口内总行数。
- `bucket_share(b)` = §2 分类法下桶 `b` 的 terminal 命令数 / 窗口内 terminal 命令数。
- `readonly_direct_rate`（只读直通命中率） = `(search_files + list_dir + git)` 调用数 / 该数加 `terminal` 的 `file_inspect` + `git` 两桶命令数（同一窗口）。
  - 基线（#232 样本，只有 search_files 可计）：1,369 / (1,369 + 1,967 + 628) = **34.5%**。
  - 基线（本机同窗口）：105 / (105 + 233 + 44) = **27.5%**。
- `cd_prefix_share` / `tail_or_err_share` = 对应形状信号命中数 / terminal 命令数。
- **护栏**（必须不上升，任一上升即停下来复盘）：窗口内 `approval_requests` 中 `action='code.modify'` 的周计数；`self_guard_events` 中 `decision='approval'` 的周计数；新工具的失败率（`Error:` 记失败的调用 / 新工具总调用）< 3%。
- 测量纪律：每次报告写清 `T`、窗口、分母、`unparsed` 数；**不跨实例比较绝对数**（只比同实例的时间序列）。

### 6.4 目标（发布后 4 周，按 7 天窗口）

| 指标 | 基线 | 目标 |
|---|---|---|
| `terminal_share` | 49.3%（#232）/ 50.6%（本机窗口） | ≤ 35% |
| `bucket_share(file_inspect)` | M1 脚本的发布前基线（不得混 v1/v2 口径） | −15 个百分点 |
| terminal 里 `ls` / `grep` / `git` 承重动词计数 | 748 / 838 / 472（#232） | 各 −50% |
| `readonly_direct_rate` | 34.5%（#232 口径） | ≥ 55% |
| `cd_prefix_share` | 57.4% | ≤ 45% |
| `tail_or_err_share` | 23.9% | ≤ 15% |
| 护栏：审批卡 / `approval` 事件 | 发布前 4 周中位数 | **不得上升** |

> 目标是**效率目标**，不是验收门禁：达不到不阻断发布，但要在 M5 报告里说明为什么（真实工作流可能本来就长这样）。

### 6.5 可见面快照（上线前必做）与回滚

- 新工具是 `read_only` ⇒ **默认可见** ⇒ `scripts/tool_visibility_snapshot.py --check` 会因「新增可见工具 = 硬失败」而红 —— 这是**设计**：加可见工具必须由人认过。
- 上线卡要求：发布后由运维跑 `python scripts/tool_visibility_snapshot.py --write` 重录基线，并在卡片里贴出「每个 profile 新增了哪两个工具」的清单；若某 profile 明确不要（例如只读审查实例），用 `capabilities.disabled_tools: [list_dir, git]` 显式否决。
- **回滚**：没有数据/迁移；回滚 = 回退提交（或上述 `disabled_tools` 即时生效，不用重启代码）。没有需要清理的持久态。

### 6.6 观察节拍

- 发布后 **第 2 周**：M1 脚本出一次 7 天窗口报告（只看趋势，不宣判）。
- 发布后 **第 4 周**：M5 报告（§6.3 全部指标 + 护栏 + 桶分布变化）；据此决定 P3（`service` / `http` 是否重开讨论，判据：`process_service` / `http` 桶占比是否仍 > 5%，且卡在**只读**形态）。

---

## 七、分阶段实现清单（M0–M5，后续建实现卡）

### M0 · 本文（docs-only，本 PR）

- 新增 `docs/design/terminal-alternatives.md`（本文）。
- 交叉引用：`docs/design/tool-system.md` §3.2 指向本文；`docs/security/self-guard.md` §4.4 / §4.5 各加一句「只读结构化工具不走这两条判据」的指针；`docs/README.md` 阅读清单 +「文档 ↔ 代码映射」行；`docs/adr/` 新增条目（落地为 `ADR-A109`）。
- 验收：`bash scripts/check-docs.sh` 绿；`bash scripts/prepush-redline-check.sh` 扫描行数 > 0 且绿；不改 `src/`、`locales/`、`contracts/`、`migrations/`；不建 tag / Release。

### M1 · 分类与度量脚本（无工具面变更）

- 新增 `scripts/tool_call_audit.py`：只读打开 `audit.db`（`--db` 可指路，默认 `$SHEPHERD_HOME/data/audit.db`）；`--window 7d|30d|all`、`--end <ts>`、`--json`；实现 §二 全部规则（R1–R5 + 七个形状信号 + `unparsed` 计数）；输出 §6.3 的指标与桶分布。
- 新增 `tests/test_tool_call_audit.py`：golden 集（≥30 条命令，逐条断言桶 + 形状信号），覆盖 `cd … && grep`、`echo "==="; ls …`、`for` 循环、`timeout 60 pytest`、heredoc、`2>&1 | tail`、`sqlite3 … SELECT`、`git status` / `git commit`、`xargs`（盲区应与文档一致）。
- 验收：golden 集全绿；在真实库上 dry-run 能复现 §2.5 的表（同窗口 481 / 全库 4,624）；脚本文档进 `scripts/README.md`。

### M2 · `list_dir`

- 新增 `src/shepherd/tools/list_dir.py`；`core/loop.py::_build_registry` 注册；`tool_limits.py` 六个常量；`concurrency.py::list_dir_is_concurrency_safe`；`gateway/status.py` `TOOL_ICONS["list_dir"]="📂"`；`locales/zh.yaml` + `en.yaml` 的 `tool.label.list_dir` / `tool.preview.list_dir`。
- 测试：`tests/test_list_dir.py`（§8.2 清单）；`tests/test_tool_policy.py` 的干净进程守卫（声明 ↔ 注册表双向）通过。
- 文档：`docs/design/tool-system.md`（§3.2 工具分组 + §5.1 边界表 + §九 测试清单）+ 本文「落地状态」一行。

### M3 · `search_files` 参数补齐

- `search_tool.py`：schema + argv 构造（rg / grep 两个引擎）+ `context` 组合校验 + description；`concurrency.py::_SEARCH_FILES_KEYS` 加三键。
- 测试：默认 argv 与输出不变（逐字节）；三个参数在两个引擎上的 argv 断言（stub 引擎）；非法组合拒绝；`tests/test_search_files*.py` 既有回归绿。
- 文档：`tool-system.md` §九 + 本文落地状态。

### M4 · `git` 只读工具

- 新增 `src/shepherd/tools/git_tool.py`；注册；`tool_limits.py` 五个常量；`concurrency.py::git_is_concurrency_safe`；`TOOL_ICONS["git"]="🌿"`；locales 标签 + 六动作文案。
- 测试：`tests/test_git_tool.py`（§8.4 清单，含 argv 硬化与「只读不变量」）。
- 文档：`tool-system.md`（§3.2 分组 + §5.1 边界表 + §九）+ `self-guard.md` §4.4 指针修一次（若 M0 的指针需要落到动作名）+ 本文落地状态。

### M5 · 采纳报告（发布后两周 / 四周）

- 用 M1 脚本出 §6.3 的指标 + 护栏 + 桶分布变化；写进看板卡与（如需）`docs/design/terminal-alternatives.md` 的「实测」小节；决定 P3（`service` / `http`）是否重开。

### 交付判据（每张实现卡都适用）

- `python -m compileall -q src` + `python -c "import shepherd"` 绿；相关 pytest 绿；`python -m shepherd.locales check` 绿；`bash scripts/check-docs.sh` 绿；`bash scripts/dev-preflight.sh push` 绿（红线扫描行数 > 0）。
- 卡片里写清：工具可见面快照需要 `--write` 重录（M2、M4 各一次）。
- **不建 tag / Release**；不动 `docs/contracts/api-v1.yaml`。

---

## 八、测试与验收

### 8.1 分类法（M1）

- golden 集逐条断言（桶 + 七个信号）。至少覆盖：`cd /x && grep -rn foo .`（file_inspect + cd_prefix）、`echo "==="; ls -la | head`（file_inspect，**不是** shell_misc）、`for f in *.py; do …; done`（shell_scripting）、`timeout 60 pytest -q`（build_test）、`cat <<'EOF' > f`（heredoc + fs_mutate）、`python3 -c "…"`（python）、`sqlite3 x.db "SELECT"`（sqlite3_cli）、`git log --oneline -5`（git）、`cd r && git commit -m x`（git，写不改变桶）、`xargs rm`（盲区 → shell_misc/other，与 §2.6 一致）。
- 同一份 fixture 两次运行输出一致（排序确定：按计数降序 + 桶名字典序）。

### 8.2 `list_dir`（M2）

- `depth=0/1/2/3` 的条目数；`depth=4` 拒绝。
- `sort=name|mtime|size` 的顺序（含同名目录/文件）；`limit` 截断 + 「showing N of M」；`limit=501` 拒绝。
- `show_hidden` 开关；重目录默认剪枝；把 `path` 指到重目录内部时放宽（与 `search_files` 同源规则）。
- 符号链接不跟随（`l` 行 + 目标不越界读）。
- `path` 是文件 / 不存在 / 无权限：三种 `Error:` 文案 + 指路。
- 项目别名（`@alias/…`）与未绑定 Project 时的 cwd 行为；越界标注不硬拒。
- 遍历上限（构造 25,000 个文件的目录树 ⇒ 在 `LIST_DIR_MAX_VISIT` 处停并说明）。
- 策略声明：`tool_policy.declare` 的 sole 声明被 `tool_policy.validate` / 干净进程守卫接受；`summary_turn` 放行；`audit_risk` 读回 `read_only`。

### 8.3 `search_files`（M3）

- 三个参数缺省 → argv 与输出**逐字节**等于改动前（快照比对）。
- `ignore_case` / `literal` / `context` → rg 与 grep 回退两条路径的 argv 都带对应开关（stub 掉 `_has_command` 分别走两路）。
- `context>0` × `target='files'` ⇒ 拒绝；`context>0` × `output_mode='count'` ⇒ 拒绝；`context=6` ⇒ 拒绝。
- 并发分类器：带新键的调用仍判 `True`；未知键仍判 `False`。

### 8.4 `git`（M4）

- `action` enum 恰好六值；写动作（`add`/`commit`/`push`/`checkout`/`reset`/`stash`/`worktree`）传进 ⇒ 被拒（未知枚举 / 非法动作）。
- argv 断言：构造的参数列表里没有 `shell=True`；`ref="--output=/tmp/x"`、`ref="-c x"`、`path="--upload-pack=…"`、`path` 含换行 ⇒ 执行前拒。
- argv 前缀包含 `--no-pager --literal-pathspecs --no-optional-locks --no-ext-diff --no-textconv -c core.fsmonitor=false -c core.quotepath=false`（diff / show 才带 `--no-textconv`）。
- **只读不变量**：在临时仓库里跑 `status` / `log` / `diff` / `show` / `branch_list` / `rev_parse` 前后，`git status --porcelain` 与工作树文件摘要一致；`.git/index` 的 mtime 不变（`--no-optional-locks`）。
- 非仓库目录 ⇒ `Error: git … (exit 128)`；`log --limit 201` 拒绝；超长输出被 `GIT_MAX_OUTPUT_BYTES` 截断并带尾标；超时（假 `git` 脚本 `sleep`）⇒ 超时文案。
- `repo` 省略时走 `project_context.resolve_paths`（别名 / 未绑定时 cwd）。
- 策略：六动作全 `read_only`；`approval_tools()` 不含 `git`；`summary_turn` 放行。

### 8.5 策略 / 可见性 / 图标 / 语言包守卫

- `tests/test_tool_policy.py`：干净进程读数（`tests/clean_registry_guard.py`）里声明 ↔ 注册表零漂移；新增动作都已在 schema `enum` 里（守卫会查两个方向）。
- `tests/test_status_reporter.py` + 图标覆盖用例：`TOOL_ICONS` 含 `list_dir` / `git`；语言包 `tool.label.*` 中英 key 集合一致（`python -m shepherd.locales check`）。
- `tests/test_tool_visibility.py`：默认可见性由声明派生（新工具对默认配置可见，`disabled_tools` 能切掉）；`scripts/tool_visibility_snapshot.py --check` 在重录前按预期红（卡片验收的一部分）。

### 8.6 端到端（手工，M2–M4 之后各一遍）

1. 让实例里一个 agent 回答「`src/shepherd/tools/` 里有什么文件、有多大」⇒ 应调 `list_dir` 而非 `ls -la`；`tool_audit` 出现 `list_dir` 行，无审批卡。
2. 问「哪个文件里出现过 `decide_scope_hint`」⇒ 应调 `search_files`（带 `content` 或 `ignore_case`）而非 `grep -rn … | head`。
3. 问「最近 5 条提交是什么」⇒ 应调 `git(action='log', limit=5)`；再问「改了什么」⇒ `git(action='status')`；都不弹审批卡。
4. 让 agent 用 terminal 跑 `git push` ⇒ 仍弹审批（证明 git 工具没有把写通道带进来）。

### 8.7 不回归清单

- `tests/test_registry.py`、`tests/test_tool_policy.py`、`tests/test_tool_result_success.py`、`tests/test_terminal_timeout.py`、`tests/test_process_tool.py`、`tests/test_search_files*.py`、`tests/test_read_file*.py`、`tests/test_tool_visibility.py`、`tests/test_self_guard*.py`、`tests/test_tool_call_scheduling*.py`、`tests/test_status_reporter.py`。
- `python -m shepherd.locales check`、`bash scripts/check-docs.sh`。

### 8.8 交付判据

- 每张卡：编译 / 冒烟 / 相关 pytest / 语言包 / 文档检查 / preflight 全绿；文档同 PR 更新（[工具系统](tool-system.md) 的清单与边界表 + 本文落地状态）。
- 不建 tag / Release；无迁移；无 `api-v1.yaml` 变更。

---

## 九、被否决的替代方案

- **(a) 把 `ls` 做成 `search_files` 的一个动作（`target="list"`）** —— 否决：`pattern` 必填与目录清单矛盾，10 个参数里 8 个在列目录时用不上（判据 3）；模型更难传对。**取 `list_dir` 独立工具**（§3.4）。
- **(b) 另起一个 `grep` 工具** —— 否决：与 `search_files` 的功能重叠（content+行号+count+files_only 都有），两个内容检索工具必然漂移；**取补齐 `search_files` 参数**。
- **(c) git 工具一次做全（含 add/commit/push）** —— 否决：git 写判据（推送一律审批 / 本地写看 `developer_mode` / 销毁档 `deny`）现在只有一份实现（`self_guard` 的命令级判据）；在工具里再实现一份 = 两份判据必然分叉，而且**新增了一个审批入口**。**只做只读六动作**。
- **(d) `http` 工具** —— 否决（本版）：新出站能力类（SSRF 白名单、凭据放哪、POST 的审批档、输出截断），`web_search` 已覆盖无 header 的 GET；#232 里 curl 只占 3.5%（本机 2.9%）。**推迟，等 §6.6 的重开判据**。
- **(e) `service` 工具** —— 否决（本版）：主机级、多 profile 共享同一 OS 用户；`systemctl --user` 的读查询虽是只读，但同工具里长出 `restart` 就是审批半径的扩张；`journalctl` 有体积与凭据风险。**推迟**。
- **(f) 把 terminal 改窄（禁掉 `ls`/`grep`/`git` 或让它们进审批）** —— 否决：会伤真实工作流（`find -exec`、`xargs`、`awk` 聚合都只能拼命令），而 `terminal` 的软提示只在「有更好的工具」时才有人改道；硬拦是反向做。
- **(g) 只改提示词 / Zone 2 加「请用工具 X」** —— 否决（作为唯一手段）：提示没有可发现性（模型看不到 `list_dir` 就不会调），也没有可审计性；[工具系统](tool-system.md) §5.3 的立场是「可见性 = 结构性能力面」，不是措辞。
- **(h) 把 `read_file` 扩成能列目录** —— 否决：`read_file` 的契约是「单文件三层访问（直读 / 区间 / 拒绝整读）」，加目录模式会破坏它的字节与分页不变量与错误语义。
- **(i) 只在技能层（L2/L3）写「不要用 ls，用 search_files」** —— 否决（作为唯一手段）：技能不约束模型面；且 L2 公共层只能走 `skill` 发布通道治理。可以配合（§6.2），不能替代工具。
- **(j) 用「bucket 里全是只读桶」的结论改审批判据（例如让桶=file_inspect 的 terminal 命令直接 allow）** —— 否决：#2.6 已经说清桶不是风险判定（同一条命令可能同时在 `&&` 后写文件）；风险判定只走 SelfGuard，本设计不碰它。

---

## 十、不做 / 已知限制

- **terminal 不变**：仍然是任意 shell 的出口（受 SelfGuard 常驻管辖）；不新增阻断、不新增审批档。
- **只做只读**：`git` 写动作、`http`、`service` 都不做（§四·4.4 / §三·3.2）；以后重开的判据在 §6.6。
- **分类法是词法的**（§2.6）：不做完整 shell 解析；`$(...)` / `bash -c` / `xargs` 内的动词看不到；首段承重不反映整条命令的风险；桶占比跨实例不可比。
- **#232 的绝对数本机复算不了**：本机 `audit.db` 同窗口只有 951 行 / 5 会话（§1.2）；数据保留策略未知 ⇒ 度量脚本每次必须带 `(窗口, n)`，且「缺失即报缺失」，不补数、不外推。
- **`sqlite3` / ad-hoc python 不在本文范围**：本机窗口 `sqlite3` 占 8.7%（外部库读），靠 `db_query` 白名单 + #282 引导 + #170/#213；本设计不动它们。
- **`list_dir` 不做递归大小汇总 / 不做 glob / 不做内容匹配** —— 那是 `search_files` 或 terminal 的事。
- **`git` 只读仍受仓库配置影响的部分**：`safe.directory`（ownership 不匹配时 git 自身拒绝 ⇒ 原样报错）、换行符 / 编码 / 大小写不敏感文件系统等；只读不变量测试在普通仓库上成立，不覆盖所有文件系统形态。
- **可见面快照会红**：上线需要人认过（§6.5），不自动放行。
- **`service` / `http` 的「重启判据」**：不是因为做不到，是因为审批半径与凭据面要先单独设计（与 #170 / #213 的「先证明再记忆」同一顺序）。

---

## 十一、代码位置与验证方式

**现有（本次只读引用，不改）**

- `src/shepherd/tools/registry.py` — 注册表 / `tool_defs()` / `detect_failure_text` / `unknown_tool_message`
- `src/shepherd/tools/tool_policy.py` — `declare` / `validate` / `report_drift` / 四个消费者访问器
- `src/shepherd/tools/tool_limits.py` — 边界登记（`SEARCH_MAX_OUTPUT_BYTES`、`TERMINAL_TIMEOUT_*` 等）
- `src/shepherd/tools/concurrency.py` — `read_file_is_concurrency_safe` / `search_files_is_concurrency_safe` / …
- `src/shepherd/tools/search_tool.py` — `search_files` / `search_files_tool` / `_build_content_argv`
- `src/shepherd/tools/read_file.py` — 三层访问与 `project_context.resolve_paths` 用法样例
- `src/shepherd/core/loop.py` — `_build_registry` / `_apply_tool_visibility`
- `src/shepherd/gateway/status.py` — `TOOL_ICONS`
- `src/shepherd/security/self_guard.py` — `check_command` / `_git_push_gate` / `_git_local_write_guard` / `_git_destructive_hit` / `_code_exec_single_unit` / `_classify_code_exec_detail`
- `scripts/tool_visibility_snapshot.py` — 可见面对拍（新增可见工具 = 硬失败）
- `scripts/check-docs.sh`、`scripts/dev-preflight.sh`、`scripts/prepush-redline-check.sh`
- `locales/zh.yaml`、`locales/en.yaml` — `tool.label.*` / `tool.preview.*`

**新增（M1–M4 实施卡）**

- `scripts/tool_call_audit.py`（M1）— §二 分类法 + §6.3 指标
- `src/shepherd/tools/list_dir.py`（M2）— `list_dir` handler + 工具定义 + 动作级声明
- `src/shepherd/tools/git_tool.py`（M4）— `git` 六动作 handler + 固定 argv 前缀 + 参数校验

**验证方式（现状即可跑）**

```bash
# 文档一致性（链接 / 映射 / 反向指针 / ADR 顺序）
bash scripts/check-docs.sh

# 提交前门禁（红线扫描；扫描行数必须 > 0）
bash scripts/dev-preflight.sh commit
bash scripts/dev-preflight.sh push

# 现有工具面守卫（改动后 M2–M4 必跑）
python3 -m pytest tests/test_tool_policy.py tests/test_tool_visibility.py tests/test_registry.py -q
python3 -m pytest tests/test_terminal_timeout.py tests/test_process_tool.py -q
python -m shepherd.locales check
```
